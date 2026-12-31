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

# On the Drafts tab: the name of the (earlier) tab whose menu shows it, instead
# of a tab of its own.
UNDER_KEY = "under"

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
            is_public = bool(public or grp.get(PUBLIC_KEY)) and not prefix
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

        Never public, whatever the mirrored tab is: drafts need a login.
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
                                            crumbs + [item.get("item")], prefix)
                    if not nested:
                        continue
                    entry = {"group": item.get("item"), "pages": nested}
                    if item.get("icon"):
                        entry["icon"] = item["icon"]
                    groups.append(entry)
            else:
                groups = collect_groups(src, src_slugs, crumbs, prefix)
            if not groups:
                continue
            entry = {"item": src.get("tab"), "groups": groups}
            if src.get("icon"):
                entry["icon"] = src["icon"]
            menus.append(entry)
        return menus

    def drafts_items(drafts):
        """The Drafts tab as menu items for another tab: "Drafts" (the mirrored
        drafts, by product) and each of its own menus. None of it is public."""
        found = [(drafts.get("tab"), drafts.get("icon"),
                  [g for m in mirror_menus(drafts) for g in m["groups"]])]
        for item in drafts.get("menu") or []:
            if item.get("hidden"):          # its pages still route
                report["hidden_pages"].extend(
                    p for g, parts, _c in walk_groups(item, [drafts["slug"]], [])
                    for p in pages_for(g, parts, root))
                continue
            slugs = [drafts["slug"]] + ([item["slug"]] if item.get("slug") else [])
            found.append((item.get("item"), item.get("icon"),
                          list(item.get("pages") or [])
                          + collect_groups(item, slugs, [drafts.get("tab"), item.get("item")])))
        out = []
        for label, icon, pages in found:
            if pages:
                out.append({"item": label, "groups": [{"group": label, "pages": pages}]})
                if icon:
                    out[-1]["icon"] = icon
        return out

    tabs = []
    for tab in nav.get("tabs") or []:
        name = tab.get("tab")
        if tab.get(UNDER_KEY):
            host = next(t for t in tabs if t["tab"] == tab[UNDER_KEY])
            items = drafts_items(tab)
            for node in items:
                collapse_nested(node["groups"])
            host["menu"] += items
            continue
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
LANDING_HEADER = ("Find answers, follow setup guides, and watch product "
                  "walkthroughs.")
HOMEPAGE_CSS = "homepage.css"
MAX_FILTERS = 12                    # homepage.css carries rules for this many tabs
VIDEO_GROUP_RE = re.compile(r"\bvideos?\b", re.I)
# Icon-tile colours, cycled over the product cards (classes in homepage.css).
# A group can pin its own with homepage.colors in navigation.json.
TILE_COLOURS = ["blue", "slate", "green", "violet", "cyan", "indigo",
                "amber", "teal", "rose"]

# Line icons (lucide), written as JSX.
_SVG_OPEN = ('<svg className="oh-i" aria-hidden="true" viewBox="0 0 24 24" fill="none" '
             'stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">')
SVG = {
    "search": '<path d="M3 11a8 8 0 1 0 16 0a8 8 0 1 0 -16 0" /><path d="m21 21-4.3-4.3" />',
    "sparkles": ('<path d="M9.94 14.06A2 2 0 0 0 8.5 12.62L2.37 11.04a.5.5 0 0 1 0-.96'
                 'L8.5 8.46A2 2 0 0 0 9.94 7.02l1.58-6.13a.5.5 0 0 1 .96 0l1.58 6.13'
                 'a2 2 0 0 0 1.44 1.44l6.13 1.58a.5.5 0 0 1 0 .96l-6.13 1.58a2 2 0 0 0'
                 '-1.44 1.44l-1.58 6.13a.5.5 0 0 1-.96 0z" /><path d="M20 3v4" />'
                 '<path d="M22 5h-4" />'),
    "monitor": ('<path d="M4 3h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z" />'
                '<path d="M8 21h8" /><path d="M12 17v4" />'),
    "phone": ('<path d="M8 2h8a2 2 0 0 1 2 2v16a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2z" />'
              '<path d="M12 18h.01" />'),
    "play": ('<path d="M9 9.003a1 1 0 0 1 1.517-.859l4.997 2.997a1 1 0 0 1 0 1.718'
             'l-4.997 2.997A1 1 0 0 1 9 14.996z" /><path d="M2 12a10 10 0 1 0 20 0a10 10 0 1 0 -20 0" />'),
    "file": ('<path d="M6 22a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2.4 2.4 0 0 1 1.704.706'
             'l3.588 3.588A2.4 2.4 0 0 1 20 8v12a2 2 0 0 1-2 2z" />'
             '<path d="M14 2v5a1 1 0 0 0 1 1h5" /><path d="M10 9H8" />'
             '<path d="M16 13H8" /><path d="M16 17H8" />'),
    "files": ('<path d="M15 2h-4a2 2 0 0 0-2 2v11a2 2 0 0 0 2 2h8a2 2 0 0 0 2-2V8z" />'
              '<path d="M15 2v6h6" /><path d="M5 7a2 2 0 0 0-2 2v11a2 2 0 0 0 2 2h8'
              'a2 2 0 0 0 1.73-1" />'),
    "book": ('<path d="M12 5v16" /><path d="M20.001 19A2 2 0 0 0 22 17V5a2 2 0 0 0-1.999-2'
             'L16 3.002A5 5 0 0 0 12 5a5 5 0 0 0-4-2H4a2 2 0 0 0-2 2v12a2 2 0 0 0 1.999 2'
             'H8a5 5 0 0 1 4 2 5 5 0 0 1 4-2z" />'),
    "history": ('<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" />'
                '<path d="M3 3v5h5" /><path d="M12 7v5l4 2" />'),
    "arrow": '<path d="M5 12h14" /><path d="m12 5 7 7-7 7" />',
    "chat": '<path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z" />',
    "external": ('<path d="M15 3h6v6" /><path d="M10 14 21 3" />'
                 '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" />'),
}


def _svg(name):
    return _SVG_OPEN + SVG[name] + "</svg>"


def _jsx(text):
    """A JSX text node that is safe whatever the text holds."""
    return "{%s}" % json.dumps(str(text), ensure_ascii=False)


def _attr(text):
    """A JSX attribute value (an expression, so quotes and & are safe)."""
    return "{%s}" % json.dumps(str(text), ensure_ascii=False)


def _icon_tag(icon, size=22):
    if isinstance(icon, dict):
        name, style = icon.get("name", ""), icon.get("style")
    else:
        name, style = icon, None
    if not name:
        return ""
    attrs = ' icon="%s"' % name
    if style:
        attrs += ' iconType="%s"' % style
    return "<Icon%s size={%d} />" % (attrs, size)


def _front_matter(root, page):
    """{title, sidebarTitle, description} read from a page's frontmatter."""
    out = {}
    path = os.path.join(root, page + ".mdx")
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read(8000)
    except OSError:
        return out
    m = re.match(r"---\s*\n(.*?)\n---", text, re.S)
    if not m:
        return out
    for key in ("title", "sidebarTitle", "description"):
        km = re.search(r"^%s:\s*(.+)$" % key, m.group(1), re.M)
        if km:
            val = km.group(1).strip()
            if val[:1] in "\"'":
                try:
                    val = json.loads(val) if val[0] == '"' else val.strip("'")
                except ValueError:
                    val = val.strip("\"'")
            out[key] = val
    return out


def _sub_links(root, grp, limit=3):
    """(label, href) for a product card: its biggest sub-groups, else its pages."""
    subs = []
    for i, page in enumerate(grp.get("pages") or []):
        if isinstance(page, dict):
            shown = public_pages(page, bool(grp.get(PUBLIC_KEY)))
            if shown and not VIDEO_GROUP_RE.search(page.get("group", "")):
                subs.append((-len(shown), i, page["group"], shown[0]))
    if subs:
        subs.sort()
        return [(label, "/" + first) for _, _, label, first in subs[:limit]]
    out = []
    for page in public_pages(grp)[:limit]:
        fm = _front_matter(root, page)
        out.append((fm.get("sidebarTitle") or fm.get("title") or page, "/" + page))
    return out


def _video_pages(group, inherited=False, inside=False):
    """Public pages that sit in a Videos group, at any depth."""
    public = inherited or bool(group.get(PUBLIC_KEY))
    inside = inside or bool(VIDEO_GROUP_RE.search(group.get("group", "")))
    out = []
    for page in group.get("pages") or []:
        if isinstance(page, dict):
            out.extend(_video_pages(page, public, inside))
        elif public and inside:
            out.append(page)
    return out


def _plural(n, noun):
    return "%d %s%s" % (n, noun, "" if n == 1 else "s")


def write_index(nav, tabs, root):
    """The front page, modelled on oloid-docs.passwordless.chatgpt.site.

    Dark hero with search + AI Search, two path cards, a filterable product
    grid, featured articles and a footer. Styled by homepage.css (scoped
    under .oloid-home); homepage.js wires the hero buttons. Content knobs
    live in the `homepage` block of navigation.json.
    """
    home = nav.get("homepage") or {}
    drafts = (drafts_tab(nav) or {}).get("tab")

    # (tab name, [(top-level group, its public pages, icon)]) - public only,
    # so sections behind the login (Advanced / Scoped APIs) are never shown.
    sections = []
    for tab in tabs:
        if tab["tab"] == drafts:
            continue
        groups = []
        for item in tab.get("menu") or [tab]:
            for grp in item.get("groups") or []:
                shown = public_pages(grp)
                if shown:
                    groups.append((grp, shown, item.get("icon") or grp.get("icon")))
        if groups:
            sections.append((tab["tab"], groups))
    if len(sections) > MAX_FILTERS:
        print("  ! homepage: %d tabs, homepage.css filters only %d"
              % (len(sections), MAX_FILTERS))

    by_name = {g["group"]: shown for _, gs in sections for g, shown, _ in gs}
    icon_of = {g["group"]: icon for _, gs in sections for g, _, icon in gs}
    all_pages, videos = set(), set()
    group_videos = {}
    for _, gs in sections:
        for grp, shown, _ in gs:
            all_pages.update(shown)
            vids = set(_video_pages(grp))
            group_videos[grp["group"]] = vids
            videos |= vids
    articles = {p for p in all_pages
                if p not in videos and not p.startswith(("changelog/", "api-reference/"))}

    def target(entry):
        if entry.get("page"):
            return entry["page"]
        shown = by_name.get(entry.get("group") or "")
        return shown[0] if shown else None

    pinned = home.get("colors") or {}
    colour_of, n_card = {}, 0
    for _, gs in sections:
        for grp, _, _ in gs:
            colour_of[grp["group"]] = pinned.get(grp["group"]) or \
                TILE_COLOURS[n_card % len(TILE_COLOURS)]
            n_card += 1

    slug_of = {p["name"]: p["slug"] for p in _products(nav, tabs, root)}

    title = home.get("title") or LANDING_TITLE
    out = ["---",
           "title: %s" % json.dumps(LANDING_TITLE),
           "description: %s" % json.dumps("Every OLOID guide and help article, by product"),
           "canonical: %s" % json.dumps(SITE_URL + "/"),
           "public: true",
           'mode: "custom"',
           "---",
           "",
           "{/* generated by build_nav.py - edit navigation.json (\"homepage\"), not this file */}",
           "",
           '<div className="oloid-home not-prose">',
           # ---- hero
           '<section className="oh-hero">',
           '  <div className="oh-wrap oh-hero-wrap">',
           '    <div className="oh-art" aria-hidden="true"></div>',
           '    <div className="oh-hero-copy">',
           '      <h1 className="oh-title">%s</h1>' % _jsx(title),
           '      <p className="oh-sub">%s</p>' % _jsx(home.get("subtitle") or LANDING_HEADER),
           ]
    out += _search_row()
    chips = [(c.get("label"), target(c), c.get("icon") or "file")
             for c in home.get("chips") or []]
    chips = [c for c in chips if c[0] and c[1]]
    if chips:
        out.append('      <div className="oh-quick" role="navigation" aria-label="Quick links">')
        for label, page, icon in chips:
            out.append('        <a href="/%s">%s%s</a>'
                       % (page, _svg(icon if icon in SVG else "file"), _jsx(label)))
        out.append('      </div>')
    out += ['    </div>', '  </div>', '</section>',
            '<div className="oh-wrap oh-body">']

    # ---- path cards
    video_first = sorted(videos)[0] if videos else None
    video_href = "/" + VIDEOS_FILE if videos else None
    paths = [("blue", "files", "Help articles", len(articles),
              "Find setup instructions and troubleshooting tips.", "/" + KB_FILE)]
    if videos and video_href:
        paths.append(("violet", "play", "Product videos", len(videos),
                      "Watch short walkthroughs of OLOID apps and admin tasks.",
                      video_href))
    out.append('<section className="oh-paths">')
    for colour, icon, label, n, blurb, href in paths:
        out += ['  <a className="oh-path oh-%s" href="%s">' % (colour, href),
                '    <span className="oh-symbol">%s</span>' % _svg(icon),
                '    <span className="oh-path-info">',
                '      <span className="oh-path-title">%s<span className="oh-badge">%s</span></span>'
                % (_jsx(label), _jsx("{:,}".format(n))),
                '      <span className="oh-path-desc">%s</span>' % _jsx(blurb),
                '    </span>',
                '    %s' % _svg("arrow").replace('className="oh-i"', 'className="oh-i oh-path-arrow"'),
                '  </a>']
    out.append('</section>')

    # ---- product grid, filtered by CSS radio buttons (no script needed)
    changelog = home.get("changelog") or {}
    out += ['<section className="oh-products">',
            '  <input type="radio" name="oh-filter" id="oh-f-0" className="oh-radio" defaultChecked />']
    for i in range(1, len(sections) + 1):
        out.append('  <input type="radio" name="oh-filter" id="oh-f-%d" className="oh-radio" />' % i)
    out += ['  <div className="oh-head">',
            '    <h2 className="oh-h2" id="browse-by-product">Browse by product</h2>',
            '    <div className="oh-filters" role="group" aria-label="Filter products">',
            '      <label htmlFor="oh-f-0">All</label>']
    for i, (name, _) in enumerate(sections, 1):
        out.append('      <label htmlFor="oh-f-%d">%s</label>' % (i, _jsx(name)))
    out += ['    </div>', '  </div>', '  <div className="oh-grid">']
    for i, (name, groups) in enumerate(sections, 1):
        for grp, shown, icon in groups:
            gname = grp["group"]
            n_art = sum(1 for p in shown if p in articles)
            n_vid = len(group_videos.get(gname) or ())
            out += ['    <div className="oh-card" data-tab="%d">' % i,
                    '      <a className="oh-main" href="/%s/%s">' % (PRODUCTS_DIR, slug_of[gname]),
                    '        <span className="oh-symbol oh-%s">%s</span>'
                    % (colour_of[gname], _icon_tag(icon)),
                    '        <span className="oh-card-title">%s</span>' % _jsx(gname),
                    '      </a>']
            links = _sub_links(root, grp)
            if links:
                out.append('      <div className="oh-topics">')
                for label, href in links:
                    out.append('        <a href="%s">%s</a>' % (href, _jsx(label)))
                out.append('      </div>')
            out.append('      <div className="oh-totals">')
            if n_art:
                out.append('        <a href="/%s">%s%s</a>'
                           % (next(p for p in shown if p in articles), _svg("file"),
                              _jsx(_plural(n_art, "article"))))
            elif not n_vid:
                out.append('        <a href="/%s">%s%s</a>'
                           % (shown[0], _svg("file"), _jsx(_plural(len(shown), "page"))))
            if n_vid:
                out.append('        <a href="/%s">%s%s</a>'
                           % (sorted(group_videos[gname], key=shown.index)[0], _svg("play"),
                              _jsx(_plural(n_vid, "video"))))
            log = changelog.get(gname)
            if log and os.path.isfile(os.path.join(root, log + ".mdx")):
                out.append('        <a className="oh-history" href="/%s" title=%s>%s<span>Changes</span></a>'
                           % (log, _attr(gname + " changelog"), _svg("history")))
            out += ['      </div>', '    </div>']
    out += ['  </div>', '</section>']

    # ---- featured pages
    featured = []
    for entry in home.get("featured") or []:
        page = target(entry)
        if not page or page not in all_pages:
            print("  ! homepage: featured page not public or not found: %s" % page)
            continue
        fm = _front_matter(root, page)
        where = next((g["group"] for _, gs in sections for g, shown, _ in gs
                      if page in shown), "")
        featured.append((page, entry.get("label") or where, where,
                         entry.get("title") or fm.get("title") or page,
                         entry.get("blurb") or fm.get("description") or ""))
    if featured:
        out += ['<section className="oh-featured">',
                '  <div className="oh-head">',
                '    <h2 className="oh-h2">Featured articles</h2>',
                '    <a className="oh-more" href="#browse-by-product">Browse all products%s</a>'
                % _svg("arrow"),
                '  </div>',
                '  <div className="oh-glist">']
        for page, label, where, ftitle, blurb in featured:
            out += ['    <a className="oh-journey" href="/%s">' % page,
                    '      <span className="oh-entry-label"><span className="oh-symbol oh-%s">%s</span>%s</span>'
                    % (colour_of.get(where, "blue"), _icon_tag(icon_of.get(where), 18), _jsx(label)),
                    '      <span className="oh-entry-title">%s</span>' % _jsx(ftitle)]
            if blurb:
                out.append('      <span className="oh-entry-desc">%s</span>' % _jsx(blurb))
            out += ['      <span className="oh-entry-foot">%s<span>Read article</span></span>' % _svg("book"),
                    '    </a>']
        out += ['  </div>', '</section>']
    out.append('</div>')

    # ---- footer
    out += _footer(nav)
    out.append('</div>')
    with open(os.path.join(root, INDEX_FILE), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(out).rstrip() + "\n")


# ---------------------------------------------------------------------------
#  Product, Knowledge Base and Videos pages (same look as the front page)
# ---------------------------------------------------------------------------
#  products/<slug>.mdx  one landing page per top-level group (a product card)
#  knowledge-base.mdx    every help article, by product and section
#  videos.mdx            every product video, by product
#  None sits in a tab (mode: custom, no sidebar), like index.mdx. Each carries
#  GENERATED_PAGE_MARK; a products/ page with the mark that a run did not
#  write is deleted. The product folders (/platforms/windows, ...) redirect to
#  their product page: those redirects are rewritten in docs.json on each run
#  (every redirect whose destination starts with /products/ is replaced).

PRODUCTS_DIR = "products"
KB_FILE = "knowledge-base"
VIDEOS_FILE = "videos"
GENERATED_PAGE_MARK = "generated by build_nav.py"
SECTION_LINKS = 5                   # article links shown per section card
VIDEO_TILES = 9                     # videos shown per product on /videos


def _slug(text):
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "section"


class _Titles(object):
    """Page path -> short title, read from frontmatter once."""
    def __init__(self, root):
        self.root, self.cache = root, {}

    def __call__(self, page):
        if page not in self.cache:
            fm = _front_matter(self.root, page)
            t = fm.get("sidebarTitle") or fm.get("title") or page.rsplit("/", 1)[-1]
            self.cache[page] = VIDEO_SUFFIX_TITLE_RE.sub("", t).strip() or t
        return self.cache[page]


VIDEO_SUFFIX_TITLE_RE = re.compile(r"\s*[-–]\s*video tutorials?\s*$", re.I)


def _products(nav, tabs, root):
    """Every top-level group on the front page, with what its pages need."""
    drafts = (drafts_tab(nav) or {}).get("tab")
    home = nav.get("homepage") or {}
    pinned = home.get("colors") or {}
    # a top-level group's folder is its tab slug + its own slug (navigation.json)
    folders = {}
    for t in nav.get("tabs") or []:
        for g in t.get("groups") or []:
            if g.get("group") and g.get("slug"):
                folders.setdefault(g["group"], "/".join(x for x in (t.get("slug"), g["slug"]) if x))
    out, used, n = [], set(), 0
    for tab in tabs:
        if tab["tab"] == drafts:
            continue
        for item in tab.get("menu") or [tab]:
            for grp in item.get("groups") or []:
                shown = public_pages(grp)
                if not shown:
                    continue
                videos = _video_pages(grp)
                folder = folders.get(grp["group"])
                if not folder:
                    folder = os.path.commonpath(shown) if len(shown) > 1 else os.path.dirname(shown[0])
                    folder = folder.replace(os.sep, "/")
                slug = _slug(folder.rsplit("/", 1)[-1] or grp["group"])
                if slug in used:
                    slug = _slug(folder.replace("/", "-"))
                used.add(slug)
                out.append({
                    "name": grp["group"], "tab": tab["tab"], "group": grp,
                    "icon": item.get("icon") or grp.get("icon"),
                    "pages": shown, "videos": [p for p in shown if p in set(videos)],
                    "folder": folder, "slug": slug,
                    "colour": pinned.get(grp["group"]) or TILE_COLOURS[n % len(TILE_COLOURS)],
                })
                n += 1
    # an article is a page in no Videos group anywhere (the front page's rule)
    all_videos = set()
    for prod in out:
        all_videos.update(prod["videos"])
    for prod in out:
        prod["articles"] = [p for p in prod["pages"] if p not in all_videos
                            and not p.startswith(("changelog/", "api-reference/"))]
    return out


def _sections(prod):
    """[(label, [public pages])] for a product: its root pages, then sub-groups.

    Videos groups are left out here (the product page lists them apart).
    """
    grp = prod["group"]
    public = bool(grp.get(PUBLIC_KEY))
    loose, subs = [], []
    for page in grp.get("pages") or []:
        if isinstance(page, dict):
            if VIDEO_GROUP_RE.search(page.get("group", "")):
                continue
            shown = public_pages(page, public)
            if shown:
                subs.append((page["group"], shown))
        elif public:
            loose.append(page)
    vids = set(prod["videos"])
    loose = [p for p in loose if p not in vids]
    out = ([("General", loose)] if loose else []) + subs
    return out


def _page_head(title, description, canonical_path, mode="custom"):
    return ["---",
            "title: %s" % json.dumps(title, ensure_ascii=False),
            "description: %s" % json.dumps(description, ensure_ascii=False),
            "canonical: %s" % json.dumps(SITE_URL + canonical_path),
            "public: true",
            'mode: "%s"' % mode,
            "---",
            "",
            "{/* %s - edit navigation.json (\"homepage\"), not this file */}" % GENERATED_PAGE_MARK,
            ""]


def _search_row(placeholder="Search the docs…"):
    """The hero search box (AI Search inside it) and the separate Ask AI button."""
    return ['      <div className="oh-search-row">',
            '        <div className="oh-search-box">',
            '          <button type="button" className="oh-search" data-oloid-open="search" aria-label="Search the docs">',
            '            %s' % _svg("search"),
            '            <span className="oh-search-text">%s</span>' % _jsx(placeholder),
            '            <kbd className="oh-kbd">Ctrl K</kbd>',
            '          </button>',
            '          <button type="button" className="oh-ai" data-oloid-open="assistant" title="Ask Mintlify\'s AI assistant">',
            '            %s' % _svg("sparkles"),
            '            <span>AI Search</span>',
            '          </button>',
            '        </div>',
            '        <button type="button" className="oh-ask" data-oloid-open="ask" title="Chat with Ask Oloid">',
            '          %s' % _svg("chat"),
            '          <span>Ask AI</span>',
            '        </button>',
            '      </div>']


def _sub_hero(crumbs, title, sub, icon_html=""):
    """A shorter hero band for the inner pages, with breadcrumbs."""
    out = ['<section className="oh-hero oh-hero-sm">',
           '  <div className="oh-wrap oh-hero-wrap">',
           '    <div className="oh-art" aria-hidden="true"></div>',
           '    <div className="oh-hero-copy">',
           '      <div className="oh-crumbs" role="navigation" aria-label="Breadcrumb">']
    for i, (label, href) in enumerate(crumbs):
        if i:
            out.append('        <span className="oh-crumb-sep">/</span>')
        out.append('        <a href="%s">%s</a>' % (href, _jsx(label)))
    out.append('      </div>')
    if icon_html:
        out.append('      <div className="oh-hero-title-row">%s<h1 className="oh-title">%s</h1></div>'
                   % (icon_html, _jsx(title)))
    else:
        out.append('      <h1 className="oh-title">%s</h1>' % _jsx(title))
    out.append('      <p className="oh-sub">%s</p>' % _jsx(sub))
    out += _search_row()
    out += ['    </div>', '  </div>', '</section>']
    return out


def _section_card(label, pages, titles, more_href, anchor=None, limit=SECTION_LINKS):
    out = ['    <div className="oh-sec"%s>' % (' id="%s"' % anchor if anchor else ""),
           '      <a className="oh-sec-head" href="/%s">' % pages[0],
           '        <span className="oh-sec-title">%s</span>' % _jsx(label),
           '        <span className="oh-sec-count">%s</span>' % _jsx(str(len(pages))),
           '      </a>',
           '      <ul className="oh-sec-list">']
    for page in pages[:limit]:
        out.append('        <li><a href="/%s">%s</a></li>' % (page, _jsx(titles(page))))
    out.append('      </ul>')
    rest = len(pages) - limit
    if rest > 0:
        out.append('      <a className="oh-sec-more" href="%s">%s%s</a>'
                   % (more_href, _jsx("View all %d" % len(pages)), _svg("arrow")))
    out.append('    </div>')
    return out


def _video_tiles(pages, titles, limit=None):
    out = ['  <div className="oh-vgrid">']
    for page in pages[:limit] if limit else pages:
        out.append('    <a className="oh-vtile" href="/%s"><span className="oh-vplay">%s</span>'
                   '<span className="oh-vtitle">%s</span></a>' % (page, _svg("play"), _jsx(titles(page))))
    out.append('  </div>')
    return out


def _footer(nav):
    foot = (nav.get("homepage") or {}).get("footer") or {}
    out = ['<div className="oh-footer" role="contentinfo">',
           '  <div className="oh-wrap oh-footer-wrap">',
           '    <span>%s</span>' % _jsx(foot.get("copyright") or "© OLOID Inc.")]
    if foot.get("links"):
        out.append('    <div className="oh-footer-links" role="navigation" aria-label="Footer">')
        for link in foot["links"]:
            out.append('      <a href=%s%s>%s</a>'
                       % (_attr(link["href"]),
                          ' target="_blank" rel="noopener noreferrer"' if link["href"].startswith("http") else "",
                          _jsx(link["label"])))
        out.append('    </div>')
    out += ['  </div>', '</div>']
    return out


def _write(root, rel, lines):
    path = os.path.join(root, rel + ".mdx")
    os.makedirs(os.path.dirname(path) or root, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines).rstrip() + "\n")


def _articles_of(prod):
    return prod["articles"]


def write_product_pages(nav, tabs, root):
    """products/<slug>.mdx for every product card. Returns the written paths."""
    titles = _Titles(root)
    changelog = (nav.get("homepage") or {}).get("changelog") or {}
    written = []
    for prod in _products(nav, tabs, root):
        arts, vids = _articles_of(prod), prod["videos"]
        bits = []
        if arts:
            bits.append(_plural(len(arts), "article"))
        if vids:
            bits.append(_plural(len(vids), "video"))
        if not bits:
            bits.append(_plural(len(prod["pages"]), "page"))
        sub = "%s in %s." % (" and ".join(bits), prod["tab"])
        icon = '<span className="oh-symbol oh-symbol-lg oh-%s">%s</span>' % (prod["colour"], _icon_tag(prod["icon"], 26))
        rel = "%s/%s" % (PRODUCTS_DIR, prod["slug"])
        out = _page_head(prod["name"], "%s documentation: %s" % (prod["name"], sub.rstrip(".")), "/" + rel)
        out.append('<div className="oloid-home not-prose">')
        out += _sub_hero([("Home", "/"), (prod["tab"], "/#browse-by-product")],
                         prod["name"], sub, icon)
        out.append('<div className="oh-wrap oh-body">')
        # quick facts row
        out.append('<div className="oh-facts">')
        if arts:
            out.append('  <a href="#sections">%s%s</a>' % (_svg("file"), _jsx(_plural(len(arts), "article"))))
        if vids:
            out.append('  <a href="#videos">%s%s</a>' % (_svg("play"), _jsx(_plural(len(vids), "video"))))
        log = changelog.get(prod["name"])
        if log and os.path.isfile(os.path.join(root, log + ".mdx")):
            out.append('  <a href="/%s">%s<span>Changelog</span></a>' % (log, _svg("history")))
        out.append('  <a href="/%s">%s<span>Open in the docs</span></a>' % (prod["pages"][0], _svg("book")))
        out.append('</div>')
        secs = _sections(prod)
        if secs:
            out += ['<section className="oh-sections">',
                    '  <div className="oh-head"><h2 className="oh-h2" id="sections">Sections</h2></div>',
                    '  <div className="oh-sec-grid">']
            for label, pages in secs:
                anchor = "s-" + _slug(label)
                out += _section_card(label, pages, titles, "/" + pages[0], anchor)
            out += ['  </div>', '</section>']
        if vids:
            out += ['<section className="oh-videos">',
                    '  <div className="oh-head"><h2 className="oh-h2" id="videos">Videos</h2>'
                    '<a className="oh-more" href="/videos">All product videos%s</a></div>' % _svg("arrow")]
            out += _video_tiles(vids, titles)
            out.append('</section>')
        out.append('</div>')
        out += _footer(nav)
        out.append('</div>')
        _write(root, rel, out)
        written.append(rel)
    # retire product pages from groups that no longer exist
    pdir = os.path.join(root, PRODUCTS_DIR)
    if os.path.isdir(pdir):
        for name in os.listdir(pdir):
            rel = "%s/%s" % (PRODUCTS_DIR, name[:-4])
            if name.endswith(".mdx") and rel not in written:
                path = os.path.join(pdir, name)
                with open(path, encoding="utf-8") as fh:
                    retired = GENERATED_PAGE_MARK in fh.read(2000)
                if retired:
                    os.remove(path)
    return written


def _filter_bar(names):
    out = ['  <input type="radio" name="oh-filter" id="oh-f-0" className="oh-radio" defaultChecked />']
    for i in range(1, len(names) + 1):
        out.append('  <input type="radio" name="oh-filter" id="oh-f-%d" className="oh-radio" />' % i)
    out.append('  <div className="oh-filters oh-filters-left" role="group" aria-label="Filter by area">')
    out.append('    <label htmlFor="oh-f-0">All</label>')
    for i, name in enumerate(names, 1):
        out.append('    <label htmlFor="oh-f-%d">%s</label>' % (i, _jsx(name)))
    out.append('  </div>')
    return out


def write_kb_page(nav, tabs, root):
    """knowledge-base.mdx: every help article, by product and section."""
    titles = _Titles(root)
    prods = [p for p in _products(nav, tabs, root) if _articles_of(p)]
    tab_names = []
    for p in prods:
        if p["tab"] not in tab_names:
            tab_names.append(p["tab"])
    total = len({a for p in prods for a in _articles_of(p)})
    out = _page_head("Knowledge Base", "Every OLOID help article, by product", "/" + KB_FILE)
    out.append('<div className="oloid-home not-prose">')
    out += _sub_hero([("Home", "/")], "Knowledge Base",
                     "%s across %d products: setup instructions, admin guides and troubleshooting."
                     % ("{:,} articles".format(total), len(prods)))
    out += ['<div className="oh-wrap oh-body">', '<section className="oh-products">']
    out += _filter_bar(tab_names)
    for p in prods:
        arts = set(_articles_of(p))
        out += ['  <div className="oh-kb-block oh-card-filter" data-tab="%d">' % (tab_names.index(p["tab"]) + 1),
                '    <div className="oh-kb-head">',
                '      <a className="oh-main" href="/%s/%s">' % (PRODUCTS_DIR, p["slug"]),
                '        <span className="oh-symbol oh-%s">%s</span>' % (p["colour"], _icon_tag(p["icon"])),
                '        <span className="oh-card-title">%s</span>' % _jsx(p["name"]),
                '      </a>',
                '      <span className="oh-kb-count">%s</span>' % _jsx(_plural(len(arts), "article")),
                '      <a className="oh-more" href="/%s/%s">Product page%s</a>' % (PRODUCTS_DIR, p["slug"], _svg("arrow")),
                '    </div>',
                '    <div className="oh-sec-grid">']
        for label, pages in _sections(p):
            pages = [x for x in pages if x in arts]
            if pages:
                out += _section_card(label, pages, titles,
                                     "/%s/%s#s-%s" % (PRODUCTS_DIR, p["slug"], _slug(label)))
        out += ['    </div>', '  </div>']
    out += ['</section>', '</div>']
    out += _footer(nav)
    out.append('</div>')
    _write(root, KB_FILE, out)
    return len(tab_names)


def write_videos_page(nav, tabs, root):
    """videos.mdx: every product video, by product."""
    titles = _Titles(root)
    prods = [p for p in _products(nav, tabs, root) if p["videos"]]
    tab_names = []
    for p in prods:
        if p["tab"] not in tab_names:
            tab_names.append(p["tab"])
    total = len({v for p in prods for v in p["videos"]})
    out = _page_head("Videos & How-tos", "Every OLOID product walkthrough video, by product", "/" + VIDEOS_FILE)
    out.append('<div className="oloid-home not-prose">')
    out += _sub_hero([("Home", "/")], "Videos & How-tos",
                     "%s: short walkthroughs of OLOID apps and admin tasks." % _plural(total, "video"))
    out += ['<div className="oh-wrap oh-body">', '<section className="oh-products">']
    out += _filter_bar(tab_names)
    for p in prods:
        out += ['  <div className="oh-kb-block oh-card-filter" data-tab="%d">' % (tab_names.index(p["tab"]) + 1),
                '    <div className="oh-kb-head">',
                '      <a className="oh-main" href="/%s/%s">' % (PRODUCTS_DIR, p["slug"]),
                '        <span className="oh-symbol oh-%s">%s</span>' % (p["colour"], _icon_tag(p["icon"])),
                '        <span className="oh-card-title">%s</span>' % _jsx(p["name"]),
                '      </a>',
                '      <span className="oh-kb-count">%s</span>' % _jsx(_plural(len(p["videos"]), "video"))]
        if len(p["videos"]) > VIDEO_TILES:
            out.append('      <a className="oh-more" href="/%s/%s#videos">%s%s</a>'
                       % (PRODUCTS_DIR, p["slug"], _jsx("All %d videos" % len(p["videos"])), _svg("arrow")))
        out.append('    </div>')
        out += ["  " + l for l in _video_tiles(p["videos"], titles, VIDEO_TILES)]
        out.append('  </div>')
    out += ['</section>', '</div>']
    out += _footer(nav)
    out.append('</div>')
    _write(root, VIDEOS_FILE, out)
    return len(tab_names)


def product_redirects(nav, tabs, root):
    """[{source, destination}] from each product's folder to its product page."""
    out = []
    for prod in _products(nav, tabs, root):
        folder = prod["folder"].strip("/")
        if not folder or os.path.isfile(os.path.join(root, folder + ".mdx")):
            continue
        out.append({"source": "/" + folder,
                    "destination": "/%s/%s" % (PRODUCTS_DIR, prod["slug"])})
    return out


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
    stranded = orphans(root, listed + report["hidden_pages"] + [INDEX_FILE[:-4], KB_FILE, VIDEOS_FILE])
    stranded = [p for p in stranded if not p.startswith(PRODUCTS_DIR + "/")]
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
    # product folders -> product pages; every redirect into /products/ is ours
    kept = [r for r in docs.get("redirects") or []
            if not str(r.get("destination", "")).startswith("/%s/" % PRODUCTS_DIR)]
    ours = product_redirects(nav, tabs, root)
    taken = {r.get("source") for r in kept}
    docs["redirects"] = kept + [r for r in ours if r["source"] not in taken]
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
    products = write_product_pages(nav, tabs, root)
    write_kb_page(nav, tabs, root)
    write_videos_page(nav, tabs, root)
    print("written: %d product pages, %s.mdx, %s.mdx, %d product redirects"
          % (len(products), KB_FILE, VIDEOS_FILE, len(ours)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
