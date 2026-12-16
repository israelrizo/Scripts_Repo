"""Three-way merge of run_by_tag.sh, tag by tag.

Every tag of a project lives in this one file and new ones go to the same place, so two engineers registering a tag
at the same time always conflict in a line merge (and `merge=union` would interleave the blocks). Here each side's
changes are taken per tag: added, edited and removed tags of both sides are kept. It only refuses when both changed
the SAME tag in different ways, or both changed the script's logic.

git runs it as a merge driver (gitops.update):  python tagmerge.py <base> <ours> <theirs>   (result goes to <ours>)
No imports from the app: it must work as a plain script.
"""
import re
import sys

ENTRY = re.compile(r'^\s*"?([^"\s()*]+)"?\)\s*$')
GROUP = re.compile(r"^\s*#\s*-{3,}\s*(.+?)\s*-{3,}\s*$")
HELP = re.compile(r"^\s*#\s*-+\s*Ayuda por defecto", re.I)
DEFAULT = re.compile(r"^\s*\*\)\s*$")
MARK = "# @@WEBAPP_TAGS_END@@"


class Conflict(Exception):
    pass


def parse(text):
    """(lines, blocks): blocks = {(tag, nth occurrence): {start, end, body, group}} inside case "$TAG" … esac."""
    lines = text.replace("\r\n", "\n").split("\n")
    blocks, seen, group, i = {}, {}, None, 0
    while i < len(lines) and not re.match(r'^\s*case\s+"?\$TAG"?\s+in', lines[i]):
        i += 1
    while i < len(lines) and not re.match(r"^\s*(esac\b|\*\)\s*$)", lines[i]):
        g, m = GROUP.match(lines[i]), ENTRY.match(lines[i])
        if g and not HELP.match(lines[i]):
            group = g.group(1)
        elif m:
            end = next((j for j in range(i, len(lines)) if ";;" in lines[j]), None)
            if end is None:
                raise Conflict(f"tag {m.group(1)} has no ';;'")
            n = seen[m.group(1)] = seen.get(m.group(1), 0) + 1
            blocks[(m.group(1), n)] = {"start": i, "end": end, "body": [x.rstrip() for x in lines[i:end + 1]],
                                       "group": group}
            i = end
        i += 1
    return lines, blocks


def _logic(lines, blocks):
    """The script without its tags, group headers and blank lines."""
    inside = {n for b in blocks.values() for n in range(b["start"], b["end"] + 1)}
    return [x.rstrip() for n, x in enumerate(lines)
            if n not in inside and x.strip() and not (GROUP.match(x) and not HELP.match(x))]


def _insert(lines, block):
    anchor = next((i for i, x in enumerate(lines) if MARK in x), None)
    if anchor is None:
        anchor = next((i for i, x in enumerate(lines) if HELP.match(x)), None)
    if anchor is None:
        anchor = next(i for i, x in enumerate(lines) if DEFAULT.match(x))
    at, new = anchor, list(block["body"]) + [""]
    if block["group"]:
        head = next((i for i, x in enumerate(lines[:anchor]) if GROUP.match(x) and GROUP.match(x).group(1) == block["group"]),
                    None)
        if head is None:
            new = [f"    # ---------------- {block['group']} ----------------"] + new
        else:
            at = next((i for i in range(head + 1, anchor) if GROUP.match(lines[i])), anchor)
    lines[at:at] = new


def merge(base, ours, theirs):
    """Merged text. Raises Conflict when the same tag or the script's logic changed on both sides."""
    (bl, bb), (ol, ob), (tl, tb) = parse(base), parse(ours), parse(theirs)
    b_logic, o_logic, t_logic = _logic(bl, bb), _logic(ol, ob), _logic(tl, tb)
    if t_logic != b_logic or o_logic == b_logic:
        if o_logic not in (b_logic, t_logic):
            raise Conflict("the script itself (not its tags) changed on both sides")
        keep, other = theirs, ob          # their file, plus what we did to the tags
        kept = tb
    else:
        keep, other, kept = ours, tb, ob  # our file (we changed its logic), plus their tags
    body = lambda d, k: d[k]["body"] if k in d else None   # noqa: E731
    changes = []
    for k in sorted(set(bb) | set(other), key=lambda k: (other.get(k) or bb[k])["start"]):
        was, now, mine = body(bb, k), body(other, k), body(kept, k)
        if now == was or now == mine:
            continue
        if mine != was:
            raise Conflict(f"tag {k[0]} was changed on both sides")
        changes.append((k, now))
    lines = keep.replace("\r\n", "\n").split("\n")
    for k, now in changes:
        cur = parse("\n".join(lines))[1]
        if now is None:
            b = cur[k]
            end = b["end"] + 1
            if end < len(lines) and not lines[end].strip():
                end += 1
            del lines[b["start"]:end]
        elif k in cur:
            lines[cur[k]["start"]:cur[k]["end"] + 1] = now
        else:
            _insert(lines, other[k])
    return "\n".join(lines)


if __name__ == "__main__":
    paths = sys.argv[1:4]
    texts = []
    for p in paths:
        with open(p, encoding="utf-8") as fh:
            texts.append(fh.read())
    try:
        result = merge(*texts)
    except Conflict as exc:
        print(f"run_by_tag.sh: {exc}", file=sys.stderr)
        sys.exit(1)
    with open(paths[1], "w", encoding="utf-8", newline="\n") as fh:
        fh.write(result)
