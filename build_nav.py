#!/usr/bin/env python3
"""
build_nav.py - turn navigation.json into the docs.json navigation.

navigation.json is the source of truth: it holds the tab / menu / group tree,
the display labels, the icons, the ordering, and the Intercom collections each
group is fed from. This script reads it, fills every group with the pages
actually present on disk, and writes the result into docs.json.

Edit navigation.json, never docs.json.

    python build_nav.py              # rewrite the docs.json navigation
    python build_nav.py --dry-run    # print the tree, write nothing
    python build_nav.py --empty      # only the groups still waiting on content

Two functions here are also imported by intercom_to_mintlify.py --migrate,
which uses them to decide where a fetched article is written:

    iter_groups(nav)  every group, with its directory and breadcrumbs
    norm(text)        normalise a 'Product :: Collection' key for matching
"""

import argparse
import html
import json
import os
import re
import sys
import unicodedata

NAV_FILE = "navigation.json"
DOCS_FILE = "docs.json"

# The main docs site. Canonical tags on public pages point here; zudoku_changelog.py
# and zudoku_api.py import it, and intercom_to_mintlify.py's DOCS_BASE_URL must
# match it.
SITE_URL = "https://docs.oloid-demo.com"

# Directories that never hold documentation pages.
SKIP_DIRS = {".git", "node_modules", "__pycache__", "images", "logo",
             "output", "auth", ".claude", ".github",
             "intercom_export", "intercom_workspaces"}

# The tab carrying this key is the Drafts tab: it mirrors every visible tab.
MIRROR_KEY = "mirror_drafts"

# A tab carrying this key shows its top-level groups as a dropdown menu at the
# top of the sidebar, so picking "Windows" shows only Windows. Directories and
# placement are unchanged: this only reshapes docs.json.
GROUP_MENU_KEY = "group_menu"

# Authentication is on for this site (Mintlify dashboard), so a page needs a
# login unless it is public. `"public": true` on a tab, menu or group in
# navigation.json is inherited by every group beneath it and written onto each
# docs.json group. Leave it off to keep a section behind the login; pages can
# narrow access further with `groups:` in their frontmatter.
PUBLIC_KEY = "public"


# ---------------------------------------------------------------------------
#  Reading navigation.json
# ---------------------------------------------------------------------------

def norm(text):
    """Normalise a "Product :: Collection" key so the two sides match.

    Intercom's own data is not tidy - "Windows Login (Healthcare )" carries a
    stray space inside the bracket, and collections drift in capitalisation -
    so case, non-breaking spaces, repeated spaces and space-before-punctuation
    are all flattened before comparing. Both the navigation file and the live
    API values go through this, so it only has to be consistent, not pretty.

    Entities are decoded first: the Intercom API returns collection names
    HTML-escaped ("Chrome Vault - Accounts &amp; Settings") while
    navigation.json spells them with a literal "&", and without this 68
    articles across 8 collections find no home.
    """
    text = html.unescape(text or "")
    text = unicodedata.normalize("NFKC", text).replace(chr(0x00a0), " ")
    parts = []
    for part in text.split("::"):
        part = re.sub(r"\s+", " ", part).strip().lower()
        part = re.sub(r"\s+([)\],.])", r"\1", part)   # "healthcare )" -> "healthcare)"
        part = re.sub(r"([(\[])\s+", r"\1", part)
        parts.append(part)
    return " :: ".join(parts)


def _slugs(node, acc):
    value = node.get("slug")
    return acc + [value] if value else acc


def walk_groups(node, slug_parts, crumbs):
    """Yield (group, slug_parts, crumbs) for `node`'s groups, depth first.

    A group may hold `groups` of its own (Windows > Windows Login > V1), and
    each nested group is a directory inside its parent's.
    """
    for grp in node.get("groups") or []:
        parts = _slugs(grp, slug_parts)
        trail = crumbs + [grp.get("group")]
        yield grp, parts, trail
        yield from walk_groups(grp, parts, trail)


def iter_groups(nav):
    """Yield (group, slug_parts, crumbs) for every group in navigation.json.

    The file nests tab -> [menu ->] group [-> group ...], and any level may
    carry a slug. `slug_parts` are the directory segments with empty slugs
    dropped, so a tab with slug "" resolves to the repository root rather than
    a directory literally called "". `crumbs` are the display
    labels, for readable log lines.
    """
    for tab in nav.get("tabs") or []:
        tab_slugs = _slugs(tab, [])
        tab_crumbs = [tab.get("tab")]
        yield from walk_groups(tab, tab_slugs, tab_crumbs)
        for item in tab.get("menu") or []:
            yield from walk_groups(item, _slugs(item, tab_slugs),
                                   tab_crumbs + [item.get("item")])


def drafts_tab(nav):
    for tab in nav.get("tabs") or []:
        if tab.get(MIRROR_KEY):
            return tab
    return None


def mirrored_tabs(nav):
    """The tabs whose drafts the Drafts tab shows: every visible tab but itself.

    Hidden tabs are left out on purpose - their drafts stay
    in their own directories, as hidden as the rest of them.
    """
    return [t for t in nav.get("tabs") or []
            if not t.get("hidden") and not t.get(MIRROR_KEY)]


def draft_directory(nav, directory):
    """Where a draft whose published home is `directory` is written instead.

    "windows/version-1/guides" -> "drafts/windows/version-1/guides". Groups
    outside the mirrored tabs are returned unchanged: Excluded keeps its
    drafts, and the Drafts tab's own menus are already under drafts/.
    """
    tab = drafts_tab(nav)
    directory = directory.replace("\\", "/")
    if not tab or not tab.get("slug"):
        return directory
    head = directory.split("/")[0]
    if head in {t.get("slug") for t in mirrored_tabs(nav) if t.get("slug")}:
        return "%s/%s" % (tab["slug"], directory)
    return directory


VIDEOS_SLUG = "videos"


def video_directory(nav, directory):
    """Where a video-only article whose home is `directory` is written instead.

    The nearest Videos group at or above it: "platforms/windows/
    windows-login/v2" -> "platforms/windows/videos", because Windows is
    the closest level that declares one. Unchanged when no ancestor has one,
    when the article is already in a Videos group, or when its group sets
    `keep_videos`.
    """
    directory = directory.replace("\\", "/")
    groups = {"/".join(parts): grp for grp, parts, _c in iter_groups(nav)}
    if (groups.get(directory) or {}).get("keep_videos"):
        return directory
    parts = directory.split("/")
    if parts[-1] == VIDEOS_SLUG:
        return directory
    while parts:
        target = "/".join(parts + [VIDEOS_SLUG])
        if target in groups:
            return target
        parts.pop()
    return directory


# ---------------------------------------------------------------------------
#  Placeholders for groups that have no pages yet
# ---------------------------------------------------------------------------
#  Mintlify fails the build on an empty group, so build_tabs leaves those out -
#  which would hide sections like Linux & Thin Clients until content exists.
#  Each declared leaf group with no pages gets an overview.mdx instead, marked
#  with PLACEHOLDER_MARK. intercom_to_mintlify.py --migrate deletes it once
#  real articles land, and so does this script when it finds other pages
#  beside it. Videos groups never get one: they appear only once they hold
#  videos.

PLACEHOLDER_MARK = "This section is a placeholder."
PLACEHOLDER_FILE = "overview.mdx"


def placeholder_groups(nav):
    """(group, slug_parts, crumbs) for every group that deserves a placeholder."""
    for tab in nav.get("tabs") or []:
        if tab.get("hidden") or tab.get(MIRROR_KEY):
            continue
        for grp, parts, crumbs in iter_groups({"tabs": [tab]}):
            if (grp.get("pages") is not None or grp.get("pages_from")
                    or grp.get("slug") == VIDEOS_SLUG
                    or grp.get("placeholder") is False):
                continue
            kids = [g for g in grp.get("groups") or [] if g.get("slug") != VIDEOS_SLUG]
            if kids:
                continue
            yield grp, parts, crumbs


def is_placeholder_file(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return PLACEHOLDER_MARK in fh.read()
    except OSError:
        return False


def write_placeholders(nav, root, dry_run=False):
    """Create or retire overview.mdx placeholders. Returns (written, removed)."""
    written, removed = [], []
    for grp, parts, crumbs in placeholder_groups(nav):
        directory = os.path.join(root, *parts)
        target = os.path.join(directory, PLACEHOLDER_FILE)
        others = [n for n in (os.listdir(directory) if os.path.isdir(directory) else [])
                  if n.endswith(".mdx") and n != PLACEHOLDER_FILE]
        if others:
            if os.path.exists(target) and is_placeholder_file(target):
                removed.append(target)
                if not dry_run:
                    os.remove(target)
            continue
        if os.path.exists(target):
            continue                      # a placeholder already, or a real overview
        written.append(target)
        if dry_run:
            continue
        name = grp.get("group") or "Overview"
        trail = " > ".join(str(c) for c in crumbs[1:-1])
        os.makedirs(directory, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("---\n")
            fh.write("title: %s\n" % json.dumps(name))
            fh.write("description: %s\n" % json.dumps(
                "Articles for %s are on the way." % name))
            fh.write('icon: "hourglass-half"\n')
            fh.write("canonical: %s\n" % json.dumps(
                "%s/%s" % (SITE_URL, os.path.relpath(target, root).replace(os.sep, "/")[:-4])))
            fh.write("---\n\n")
            fh.write("{/* %s build_nav.py wrote it because the group has no pages; "
                     "it is deleted automatically once articles land here. */}\n\n"
                     % PLACEHOLDER_MARK)
            fh.write("Articles for **%s**%s are on the way.\n"
                     % (name, " (%s)" % trail if trail else ""))
    return written, removed


def load_nav(root=".", filename=NAV_FILE):
    with open(os.path.join(root, filename), encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
#  Filling groups from disk
# ---------------------------------------------------------------------------

def group_dir(grp, slug_parts, prefix=""):
    """The directory a group's pages live in, as a docs-relative path.

    `pages_from` points at another group's directory: Healthcare is written
    once under Windows > Version 1 and listed a second time under
    Resources > Industries, so the second group borrows the first's files.
    `prefix` is the Drafts tab's slug when listing a group's drafts, so a
    borrowed directory is borrowed from the drafts side too.
    """
    if grp.get("pages_from"):
        directory = grp["pages_from"].replace("\\", "/").strip("/")
    else:
        directory = "/".join(slug_parts)
    return "/".join(p for p in (prefix, directory) if p)


def pages_for(grp, slug_parts, root, prefix=""):
    """Page paths for one group, in sidebar order.

    An explicit `pages` list wins, to pin an order. Otherwise the group's own
    directory is listed, one level only:
    a nested directory belongs to a different group and would otherwise be
    claimed twice.
    """
    if grp.get("pages") is not None and not prefix:
        return list(grp["pages"])

    directory = group_dir(grp, slug_parts, prefix)
    absolute = os.path.join(root, directory) if directory else root
    if not os.path.isdir(absolute):
        return []

    pages = []
    for name in sorted(os.listdir(absolute)):
        if not name.endswith(".mdx"):
            continue
        stem = name[:-4]
        pages.append("%s/%s" % (directory, stem) if directory else stem)
    return pages


# ---------------------------------------------------------------------------
#  Sub-groups from Intercom collections
# ---------------------------------------------------------------------------
#  A group's own pages (the ones in its directory) are laid out the way
#  Intercom filed them: one collapsed sub-group per sub-collection, nested
#  where Intercom nests them (Manage Agents > Advanced User Sync), and the
#  rest at the group's root. Which collection an article came from is read
#  from intercom_manifest.json (its `intercom_path`). The rules:
#
#  - Root: pages placed by a title rule or with no collection, pages filed in
#    the group's own parent collection, and pages of any collection listed in
#    the group's `root_collections`.
#  - The group's parent collection is the path prefix shared by at least 90%
#    of its pages (a single shared collection steps up one level, so it can
#    still be a sub-group). With no shared prefix - a Videos group fed from
#    several products - each page is grouped by its last collection only.
#  - Labels: `collection_labels` in navigation.json (raw Intercom name ->
#    sidebar label), else the name with the group's and product names cut.
#  - Order: the group's `subgroup_order` (labels), then alphabetical.
#
#  Groups with an explicit `pages` list (API Reference, Changelog) or
#  `"no_split": true` keep their own order. Pages unknown to the manifest
#  (written in Mintlify, not migrated) sit at the root. Every nested group is
#  collapsed by default.

MANIFEST_FILE = "intercom_manifest.json"
ROOT_SHARE = 0.9
UNASSIGNED = "_Unassigned"
VIDEO_IDS = set()
_MANIFEST = {}


def manifest_index(root):
    """{page path without .mdx: (intercom path list, placed by title?)}"""
    if root in _MANIFEST:
        return _MANIFEST[root]
    index = {}
    path = os.path.join(root, MANIFEST_FILE)
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        for art in data.get("articles") or []:
            rel = (art.get("file") or "").replace("\\", "/")
            if not rel.endswith(".mdx"):
                continue
            parts = [p.strip() for p in (art.get("intercom_path") or "").split(" / ") if p.strip()]
            if parts == [UNASSIGNED]:
                parts = []
            index[rel[:-4]] = (parts, art.get("placed_by") == "title")
    _MANIFEST[root] = index
    return index


def _squash(text):
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def clean_label(raw, group_label, labels):
    """Sidebar label for an Intercom collection name."""
    if raw in labels:
        return labels[raw]
    text = re.sub(r"\s+", " ", raw).strip()
    for name in (group_label, "Video Tutorials", "Videos", "Video"):
        if not name:
            continue
        esc = re.escape(name)
        text = re.sub(r"(?i)^\s*%s\s*[-–:]\s*" % esc, "", text)
        text = re.sub(r"(?i)\s*[-–:]\s*%s\s*$" % esc, "", text)
    return text.strip(" -:") or raw


def _majority_prefix(paths):
    n = len(paths)
    for k in range(max(len(p) for p in paths), 0, -1):
        counts = {}
        for p in paths:
            if len(p) >= k:
                counts[tuple(p[:k])] = counts.get(tuple(p[:k]), 0) + 1
        if counts:
            best, hits = max(counts.items(), key=lambda kv: kv[1])
            if hits >= ROOT_SHARE * n:
                return list(best)
    return []


def collection_groups(grp, pages, root, public, labels):
    """(root pages, [sub-group entries]) for one group's own pages."""
    index = manifest_index(root)
    roots = set(grp.get("root_collections") or [])
    label = grp.get("group") or ""
    loose, items = [], []
    for page in pages:
        parts, by_title = index.get(page, ([], False))
        if by_title or not parts or parts[-1] in roots:
            loose.append(page)
        else:
            items.append((page, parts))

    base = _majority_prefix([p for _, p in items]) if items else []
    if items and all(p == base for _, p in items):
        base = base[:-1]                    # one shared collection: keep it a sub-group

    tree = {"kids": {}, "pages": []}
    for page, parts in items:
        if base and parts[:len(base)] == base:
            rel = parts[len(base):]
        else:
            rel = parts[-1:]
        if not rel:
            loose.append(page)
            continue
        node = tree
        for seg in rel:
            node = node["kids"].setdefault(seg, {"kids": {}, "pages": []})
        node["pages"].append(page)

    # a top-level sub-group named like the group itself is the group's root
    for raw in list(tree["kids"]):
        if _squash(clean_label(raw, label, labels)) == _squash(label):
            node = tree["kids"].pop(raw)
            loose.extend(node["pages"])
            tree["kids"].update(node["kids"])

    order = {name: i for i, name in enumerate(grp.get("subgroup_order") or [])}

    def build(node, depth):
        out = []
        for raw, kid in node["kids"].items():
            name = clean_label(raw, label, labels)
            entry = {"group": name, "expanded": False,
                     "pages": sorted(kid["pages"]) + build(kid, depth + 1)}
            if public:
                entry[PUBLIC_KEY] = True
            out.append(entry)
        out.sort(key=lambda e: (order.get(e["group"], len(order)), e["group"].lower()))
        return out

    return sorted(loose), build(tree, 0)


def collapse_nested(groups, depth=0):
    """Mark every group below the sidebar headers as collapsed by default."""
    for g in groups:
        if not isinstance(g, dict):
            continue
        if depth > 0:
            g.setdefault("expanded", False)
        collapse_nested([p for p in g.get("pages") or [] if isinstance(p, dict)], depth + 1)


def build_tabs(nav, root, report):
    """navigation.json -> the docs.json `tabs` array.

    A group with no pages yet is left out rather than emitted empty, because
    Mintlify fails the build on a group with nothing in it; the group returns
    by itself once its collection is migrated. Hidden tabs are dropped too:
    docs.json has no tab-level `hidden`, and their pages still route.
    """
    def collect_groups(node, slug_parts, crumbs, prefix="", public=False):
        """Groups of `node`, nested groups included.

        Inside a group, its sub-sections come first, then its own pages, and
        its Videos group last, so "Windows Login" opens on V1 / V2 rather
        than on a long list of general articles.

        `public` is inherited: a tab, menu or group carrying `"public": true`
        in navigation.json makes every group beneath it public in docs.json.
        The site has authentication on, so a group without it needs a login.
        """
        out = []
        for grp in node.get("groups") or []:
            parts = slug_parts + ([grp["slug"]] if grp.get("slug") else [])
            pages = pages_for(grp, parts, root, prefix)
            trail = crumbs + [grp.get("group")]
            is_public = bool(public or grp.get(PUBLIC_KEY))
            children = collect_groups(grp, parts, trail, prefix, is_public)
            if not pages and not children:
                if not prefix:          # a group with no drafts is the norm
                    report["empty"].append(" > ".join(str(c) for c in trail))
                continue
            videos = [c for c, g in zip(children, _kept(grp, children))
                      if g.get("slug") == VIDEOS_SLUG]
            for v in videos:
                VIDEO_IDS.add(id(v))
            others = [c for c in children if c not in videos]
            if grp.get("pages") is None and not grp.get("no_split"):
                loose, subs = collection_groups(grp, pages, root, is_public,
                                                nav.get("collection_labels") or {})
                listed = loose + subs + others + videos
            else:
                listed = others + pages + videos
            entry = {"group": grp.get("group"), "pages": listed}
            if grp.get("icon"):
                entry["icon"] = grp["icon"]
            if grp.get("tag"):
                entry["tag"] = grp["tag"]
            if is_public:
                entry[PUBLIC_KEY] = True
            out.append(entry)
            report["pages"] += len(pages)
        return out

    def _kept(grp, children):
        """The navigation.json groups behind `children`, matched by label."""
        by_label = {}
        for g in grp.get("groups") or []:
            by_label.setdefault(g.get("group"), g)
        return [by_label.get(c.get("group"), {}) for c in children]

    def _header(grp, pages):
        head = {"group": grp["group"], "pages": pages}
        if grp.get("icon"):
            head["icon"] = grp["icon"]
        if grp.get(PUBLIC_KEY):
            head[PUBLIC_KEY] = True
        return head

    def group_to_menu(grp):
        """A built top-level group -> a menu item.

        A menu item holds groups only, so the group's own pages are wrapped
        in a group of the same name, kept in place between its sub-groups
        and its Videos group.
        """
        # Sidebar headers cannot collapse, so every section gets exactly one -
        # its own name - and everything under it (sub-sections such as
        # Windows Login or Users, then How to / Others / Videos) is a
        # collapsible group, closed until clicked. Hand-ordered sections (API
        # Reference, Changelog) keep their order; they are only not split.
        groups = [_header(grp, list(grp["pages"]))]
        entry = {"item": grp["group"], "groups": groups}
        if grp.get("icon"):
            entry["icon"] = grp["icon"]
        return entry

    def mirror_menus(drafts):
        """One menu per visible tab, holding that tab's drafts.

        docs.json has one level fewer than tab > menu > group needs here, so
        the mirrored tab's menus become groups and its groups nest inside
        them - Mintlify renders a group inside a group's `pages`.
        """
        prefix = drafts["slug"]
        menus = []
        for src in mirrored_tabs(nav):
            src_slugs = [src["slug"]] if src.get("slug") else []
            crumbs = [drafts.get("tab"), src.get("tab")]
            if src.get("menu"):
                groups = []
                for item in src["menu"]:
                    item_slugs = src_slugs + ([item["slug"]] if item.get("slug") else [])
                    nested = collect_groups(item, item_slugs,
                                            crumbs + [item.get("item")], prefix,
                                            src.get(PUBLIC_KEY) or item.get(PUBLIC_KEY))
                    if not nested:
                        continue
                    entry = {"group": item.get("item"), "pages": nested}
                    if item.get("icon"):
                        entry["icon"] = item["icon"]
                    groups.append(entry)
            else:
                groups = collect_groups(src, src_slugs, crumbs, prefix,
                                        src.get(PUBLIC_KEY))
            if not groups:
                continue
            entry = {"item": src.get("tab"), "groups": groups}
            if src.get("icon"):
                entry["icon"] = src["icon"]
            menus.append(entry)
        return menus

    tabs = []
    for tab in nav.get("tabs") or []:
        name = tab.get("tab")
        if tab.get("hidden"):
            # Not emitted - docs.json has no tab-level `hidden` - but its
            # pages still route, so they are recorded and must not then be
            # reported as unclaimed.
            report["hidden"].append(name)
            for grp, parts, _crumbs in iter_groups({"tabs": [tab]}):
                report["hidden_pages"].extend(pages_for(grp, parts, root))
            continue
        tab_slugs = [tab["slug"]] if tab.get("slug") else []

        if tab.get("menu") or tab.get(MIRROR_KEY):
            menus = mirror_menus(tab) if tab.get(MIRROR_KEY) else []
            for item in tab.get("menu") or []:
                item_slugs = tab_slugs + ([item["slug"]] if item.get("slug") else [])
                groups = collect_groups(item, item_slugs, [name, item.get("item")],
                                        public=tab.get(PUBLIC_KEY) or item.get(PUBLIC_KEY))
                if not groups:
                    continue
                entry = {"item": item.get("item"), "groups": groups}
                if item.get("icon"):
                    entry["icon"] = item["icon"]
                menus.append(entry)
            if not menus:
                report["skipped_tabs"].append(name)
                continue
            built = {"tab": name, "menu": menus}
        else:
            groups = collect_groups(tab, tab_slugs, [name], public=tab.get(PUBLIC_KEY))
            if not groups:
                report["skipped_tabs"].append(name)
                continue
            if tab.get(GROUP_MENU_KEY):
                built = {"tab": name, "menu": [group_to_menu(g) for g in groups]}
            else:
                built = {"tab": name, "groups": groups}

        for node in built.get("menu") or [built]:
            collapse_nested(node.get("groups") or [])
        if tab.get("icon"):
            built["icon"] = tab["icon"]
        tabs.append(built)
    return tabs


# ---------------------------------------------------------------------------
#  index.mdx - the landing page
# ---------------------------------------------------------------------------

INDEX_FILE = "index.mdx"
LANDING_TITLE = "OLOID documentation"
LANDING_HEADER = ("Set up and use every OLOID product. Pick a section below, "
                  "or use the tabs above.")


def _card_icon(icon):
    """docs.json icon (a name, or {name, style}) -> Card attributes."""
    if isinstance(icon, dict):
        attrs = ' icon="%s"' % icon.get("name", "")
        if icon.get("style"):
            attrs += ' iconType="%s"' % icon["style"]
        return attrs
    return ' icon="%s"' % icon if icon else ""


def _first_page(pages):
    flat = flat_pages(pages)
    return flat[0] if flat else None


def write_index(nav, tabs, root):
    """A card per section of every visible tab, with its article count."""
    drafts = (drafts_tab(nav) or {}).get("tab")
    out = ["---",
           "title: %s" % json.dumps(LANDING_TITLE),
           "description: %s" % json.dumps("Every OLOID guide and help article, by product"),
           "canonical: %s" % json.dumps(SITE_URL + "/"),
           "public: true",
           "---",
           "",
           "{/* generated by build_nav.py - edit navigation.json, not this file */}",
           "",
           LANDING_HEADER,
           ""]
    for tab in tabs:
        if tab["tab"] == drafts:
            continue
        sections = []                       # (heading or None, [groups])
        if tab.get("menu"):
            for item in tab["menu"]:
                sections.append((item.get("item"), item.get("groups") or []))
        else:
            sections.append((None, tab.get("groups") or []))
        # index.mdx is public: a group is listed only for its public pages, so
        # sections behind the login (Advanced / Scoped APIs) are never
        # advertised. A group that is not public itself but holds public
        # sub-groups (API Reference) is listed with those pages only.
        sections = [(h, [(g, public_pages(g)) for g in gs]) for h, gs in sections]
        sections = [(h, [(g, ps) for g, ps in gs if ps]) for h, gs in sections]
        sections = [(h, gs) for h, gs in sections if gs]
        if not sections:
            continue
        out += ["## %s" % tab["tab"], ""]
        for heading, groups in sections:
            if heading:
                out += ["### %s" % heading, ""]
            out.append("<Columns cols={3}>")
            for grp, shown in groups:
                n = len(shown)
                first = shown[0]
                href = ' href="/%s"' % first if first else ""
                out.append('  <Card title=%s%s%s>'
                           % (json.dumps(grp["group"]), _card_icon(grp.get("icon")), href))
                out.append("    %d article%s" % (n, "" if n == 1 else "s"))
                out.append("  </Card>")
            out += ["</Columns>", ""]
    with open(os.path.join(root, INDEX_FILE), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(out).rstrip() + "\n")


def public_pages(group, inherited=False):
    """Pages of a docs.json group that are public (own flag or an ancestor's)."""
    public = inherited or bool(group.get(PUBLIC_KEY))
    out = []
    for page in group.get("pages") or []:
        if isinstance(page, dict):
            out.extend(public_pages(page, public))
        elif public:
            out.append(page)
    return out


def flat_pages(pages):
    """Page paths in a docs.json `pages` list, descending into nested groups."""
    out = []
    for page in pages:
        if isinstance(page, dict):
            out.extend(flat_pages(page.get("pages") or []))
        else:
            out.append(page)
    return out


def orphans(root, listed):
    """Pages on disk that no group claims - they would be unreachable."""
    found = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if name.endswith(".mdx"):
                rel = os.path.relpath(os.path.join(dirpath, name), root)
                found.add(rel.replace(os.sep, "/")[:-4])
    return sorted(found - set(listed))


def expected_counts(root, nav):
    """{group id: how many Intercom articles are destined for it}

    Read from the article inventory exported by oloid.py, so a section can be
    shown as "3 of 49 migrated" rather than just "3". Returns an empty mapping
    when the export is absent - the count is a convenience, not a dependency.
    """
    path = os.path.join(root, "output", "_all_articles.csv")
    if not os.path.isfile(path):
        return {}, 0
    import csv, io
    per_collection = {}
    total = 0
    with io.open(path, encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            key = norm("%s :: %s" % (row.get("product"), row.get("collection")))
            per_collection[key] = per_collection.get(key, 0) + 1
            total += 1
    counts = {}
    for grp, parts, crumbs in iter_groups(nav):
        n = sum(per_collection.get(norm(c), 0) for c in grp.get("collections") or [])
        counts[id(grp)] = n
    return counts, total


def print_tree(nav, root):
    """Every section and subsection, with pages on disk and articles expected."""
    counts, total = expected_counts(root, nav)
    grand_on_disk = grand_expected = 0

    for tab in nav.get("tabs") or []:
        name = tab.get("tab")
        rows = []
        tab_slugs = [tab["slug"]] if tab.get("slug") else []

        def rows_for(node, slug_parts, depth):
            got = exp = 0
            for grp in node.get("groups") or []:
                parts = slug_parts + ([grp["slug"]] if grp.get("slug") else [])
                pages = len(pages_for(grp, parts, root))
                want = counts.get(id(grp), 0)
                at = len(rows)
                rows.append((depth, grp.get("group"), pages, want,
                             len(grp.get("collections") or [])))
                sub_got, sub_exp = rows_for(grp, parts, depth + 1)
                if sub_got or sub_exp:
                    rows[at] = (depth, grp.get("group"), pages + sub_got,
                                want + sub_exp, None)
                got += pages + sub_got
                exp += want + sub_exp
            return got, exp

        tab_got, tab_exp = rows_for(tab, tab_slugs, 1)
        for item in tab.get("menu") or []:
            item_slugs = tab_slugs + ([item["slug"]] if item.get("slug") else [])
            at = len(rows)
            got, exp = rows_for(item, item_slugs, 2)
            rows.insert(at, (1, item.get("item"), got, exp, None))
            tab_got += got
            tab_exp += exp

        flag = "  (hidden)" if tab.get("hidden") else ""
        print("")
        print("%-40s %5d / %-5d%s" % (name, tab_got, tab_exp, flag))
        for depth, label_, got, want, ncoll in rows:
            pad = "   " * depth
            note = ""
            if ncoll == 0:
                note = "   no collections mapped"
            elif want and not got:
                note = "   not migrated yet"
            elif want and got < want:
                note = "   partial"
            print("%s%-*s %5d / %-5d%s"
                  % (pad, 37 - len(pad), (label_ or "")[:37 - len(pad)], got, want, note))
        grand_on_disk += tab_got
        grand_expected += tab_exp

    print("")
    print("=" * 62)
    print("%-40s %5d / %-5d" % ("TOTAL  (on disk / expected)", grand_on_disk, grand_expected))
    if total:
        # A collection listed in two groups is counted once per group, so the
        # expected column adds up to more than the export holds. Healthcare is
        # the intended case: reachable from Windows > Version 1 and again from
        # Resources > Industries, one set of files in two sidebars.
        distinct = set()
        for grp, _parts, _crumbs in iter_groups(nav):
            distinct.update(norm(c) for c in grp.get("collections") or [])
        counted = sum(1 for grp, _p, _c in iter_groups(nav)
                      for _ in (grp.get("collections") or []))
        print("%d article(s) in the Intercom export" % total)
        if counted > len(distinct):
            print("expected exceeds that because %d collection(s) are listed in "
                  "more than one group" % (counted - len(distinct)))


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--dry-run", action="store_true", help="print, write nothing")
    ap.add_argument("--empty", action="store_true",
                    help="list the groups still waiting on content")
    ap.add_argument("--tree", action="store_true",
                    help="every section and subsection, migrated vs expected")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    nav = load_nav(root)
    report = {"pages": 0, "empty": [], "hidden": [], "hidden_pages": [],
              "skipped_tabs": []}
    # placeholders first, so the sections they hold open are listed below
    placed, retired = write_placeholders(
        nav, root, dry_run=args.dry_run or args.tree or args.empty)
    tabs = build_tabs(nav, root, report)

    if args.tree:
        print_tree(nav, root)
        return 0

    if args.empty:
        print("%d group(s) with no pages yet\n" % len(report["empty"]))
        for trail in report["empty"]:
            print("   %s" % trail)
        return 0

    listed = []
    for tab in tabs:
        for node in tab.get("menu") or [tab]:
            for grp in node.get("groups") or []:
                listed.extend(flat_pages(grp["pages"]))

    count = lambda g: len(flat_pages(g["pages"]))
    print("=" * 68)
    for tab in tabs:
        kids = tab.get("menu") or tab.get("groups") or []
        total = sum(count(g) for k in kids for g in (k.get("groups") or [k]))
        print("%-34s %4d" % (tab["tab"], total))
        for k in kids:
            groups = k.get("groups") or [k]
            if k.get("groups"):
                print("   %-31s %4d" % (k.get("item"), sum(count(g) for g in groups)))
            for g in groups:
                pad = "      " if k.get("groups") else "   "
                print("%s%-28s %4d" % (pad, g["group"], count(g)))
    print("=" * 68)
    print("%d pages in %d tab(s)" % (report["pages"], len(tabs)))
    if report["hidden"]:
        print("hidden tabs, not emitted : %s  (%d page(s), still routable)"
              % (", ".join(report["hidden"]), len(report["hidden_pages"])))
    if report["skipped_tabs"]:
        print("tabs with no content yet : %s" % ", ".join(report["skipped_tabs"]))
    print("groups awaiting content  : %d   (--empty to list)" % len(report["empty"]))
    print("placeholders             : %d %s, %d retired"
          % (len(placed), "to write" if args.dry_run else "written", len(retired)))

    # index.mdx is in no tab, but it is the page at / and must stay
    stranded = orphans(root, listed + report["hidden_pages"] + [INDEX_FILE[:-4]])
    if stranded:
        print("\n%d page(s) on disk that no group claims:" % len(stranded))
        for page in stranded[:15]:
            print("   %s" % page)
        if len(stranded) > 15:
            print("   ... and %d more" % (len(stranded) - 15))

    if args.dry_run:
        return 0

    docs_path = os.path.join(root, DOCS_FILE)
    with open(docs_path, encoding="utf-8") as fh:
        docs = json.load(fh)
    docs["navigation"] = {"tabs": tabs}
    navbar = nav.get("navbar") or {}
    if navbar.get("links") is not None or navbar.get("primary"):
        keep = {k: v for k, v in navbar.items()
                if k in ("links", "primary") and v}
        if keep:
            docs["navbar"] = keep
    with open(docs_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(docs, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    print("\nwritten to %s" % docs_path)
    write_index(nav, tabs, root)
    print("written to %s" % os.path.join(root, INDEX_FILE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
