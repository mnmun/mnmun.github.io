from __future__ import annotations

import argparse
import json
import posixpath
import re
import shutil
import sys

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from jinja2 import (
    Environment,
    FileSystemLoader,
    TemplateError,
    select_autoescape,
)
from markupsafe import Markup
from wenmode import HTMLRenderer, Wenmode
from wenmode.ast import find_all
from wenmode.nodes import Image, Link, Root
from wenmode.plugins import frontmatter, heading_ids
from wenmode.presets import github

MARKDOWN_SUFFIXES = {".md"}
ALLOWED_URL_SCHEMES = {"http", "https", "mailto", "tel"}

TEMPLATE_NAME = "template.html"
STYLE_NAME = "style.css"

PARENT_EXTENDS_RE = re.compile(r"{%-?\s*extends\s+parent\s*-?%}")


class BuildError(Exception):
    "Build error"


@dataclass
class Page:
    source: Path
    root: Root
    title: str
    output: str
    section: Section


@dataclass
class Section:
    path: Path
    title: str
    pages: list[Page] = field(default_factory=list)
    subsections: list[Section] = field(default_factory=list)
    parent: Section | None = None

    @property
    def output(self) -> str:
        if self.path == Path("."):
            return "index.html"
        return (self.path / "index.html").as_posix()


@dataclass
class BuildResult:
    root: Section
    all_pages: list[Page]
    all_sections: dict[Path, Section]
    pages_by_source: dict[Path, Page]
    pages_by_output: dict[str, Page]


@dataclass
class Context:
    root: Path
    pages_by_source: dict[Path, Page]
    warnings: list[str]
    base: str
    copy_files: set[Path]


def build_wenmode(*, unsafe_html: bool) -> Wenmode:
    renderer = HTMLRenderer(escape=not unsafe_html)
    return Wenmode(
        github(),
        renderer=renderer,
        plugins=[frontmatter, heading_ids],
    )


def iter_source_files(source: Path, output: Path) -> Iterator[Path]:
    dir_to_ignore = (
        output.relative_to(source) if output.is_relative_to(source) else None
    )

    for path in source.rglob("*"):
        if not path.is_file():
            continue

        rel_path = path.relative_to(source)

        if dir_to_ignore is not None and dir_to_ignore in rel_path.parents:
            continue

        yield path


def find_markdown_files(source_dir: Path, output_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in iter_source_files(source_dir, output_dir)
        if path.suffix.lower() in MARKDOWN_SUFFIXES
    )


def build_site(source: Path, output: Path, wen: Wenmode) -> BuildResult:
    files = find_markdown_files(source, output)
    if not files:
        raise BuildError(f"no Markdown files found in {source}")

    all_sections: dict[Path, Section] = {}
    root = Section(
        path=Path("."),
        title=source.name,
    )
    all_sections[Path(".")] = root

    def add_section(path: Path) -> Section:
        if not path.parts:
            path = Path(".")

        section = all_sections.get(path)

        if section is not None:
            return section

        section = Section(
            path=path,
            title=path.name,
        )
        all_sections[path] = section
        parent = add_section(path.parent)
        section.parent = parent
        parent.subsections.append(section)
        return section

    all_pages: list[Page] = []
    pages_by_source: dict[Path, Page] = {}
    pages_by_output: dict[str, Page] = {}

    for file in files:
        path = file.relative_to(source)
        section = add_section(path.parent)
        text = file.read_text(encoding="utf-8")
        is_index = path.stem.lower() == "index"
        title = section.title if is_index else file.stem
        output = section.output if is_index else path.with_suffix(".html").as_posix()

        page = Page(
            source=file,
            root=wen.parse(text),
            title=title,
            output=output,
            section=section,
        )

        pages_by_output[output] = page
        pages_by_source[file.resolve()] = page
        section.pages.append(page)
        all_pages.append(page)

    for section in all_sections.values():
        section.pages.sort(key=lambda p: (p.title.casefold(), p.title))
        section.subsections.sort(key=lambda s: (s.title.casefold(), s.title))

    all_pages.sort(key=lambda p: (p.title.casefold(), p.title))

    return BuildResult(
        root=root,
        all_pages=all_pages,
        all_sections=all_sections,
        pages_by_source=pages_by_source,
        pages_by_output=pages_by_output,
    )


def nearest_template(root: Path, start: Path) -> Path | None:
    try:
        start.relative_to(root)
    except ValueError:
        return None

    current = start

    while True:
        candidate = current / TEMPLATE_NAME

        if candidate.is_file():
            return candidate

        if current == root:
            return None

        current = current.parent


class TemplateLoader(FileSystemLoader):
    def __init__(self, root: Path) -> None:
        super().__init__(str(root))
        self.root = root.resolve()

    def get_source(self, environment: Environment, template: str):
        source, filename, uptodate = super().get_source(environment, template)

        if filename is None:
            return source, filename, uptodate

        path = Path(filename)

        try:
            path.relative_to(self.root)
        except ValueError:
            return source, filename, uptodate

        parent = nearest_template(self.root, path.parent.parent)

        if parent is None:
            replacement = ""
        else:
            parent_name = parent.relative_to(self.root).as_posix()
            replacement = "{% extends " + json.dumps(parent_name) + " %}"

        new_source, count = PARENT_EXTENDS_RE.subn(replacement, source)

        if count == 0:
            return source, filename, uptodate

        return new_source, filename, uptodate


def make_url_for(base: str, output: str) -> Callable[[object], str]:
    output_dir = posixpath.dirname(output) or "."
    prefix = base.rstrip("/")

    def url_for(target: object) -> str:
        rel = target.output if isinstance(target, (Page, Section)) else str(target)

        if base:
            return f"{prefix}/{quote(rel)}"

        return quote(posixpath.relpath(rel, start=output_dir))

    return url_for


def style_files(
    root: Path,
    path: Path,
) -> list[Path]:
    try:
        path.relative_to(root)
    except ValueError:
        return []

    dirs: list[Path] = []
    current = path
    while True:
        dirs.append(current)
        if current == root:
            break
        current = current.parent
    dirs.reverse()

    return [
        directory / STYLE_NAME
        for directory in dirs
        if (directory / STYLE_NAME).is_file()
    ]


def validate(
    result: BuildResult,
    source: Path,
) -> None:
    errors: list[str] = []

    for section in sorted(
        result.all_sections.values(),
        key=lambda section: section.path.as_posix(),
    ):
        if not any(page.output == section.output for page in section.pages):
            label = (source / section.path).as_posix()
            errors.append(f"{label}: missing index.md")

    checked: set[Path] = set()

    for page in result.all_pages:
        path = page.source.parent

        if path in checked:
            continue

        checked.add(path)

        if nearest_template(source, path) is None:
            label = path.as_posix()
            errors.append(f"{label}: missing {TEMPLATE_NAME}")

        if not style_files(source, path):
            label = path.as_posix()
            errors.append(f"{label}: missing {STYLE_NAME}")

    if errors:
        details = "\n".join(f"  - {error}" for error in errors)
        raise BuildError(f"required files are missing:\n{details}")


def resolve_url(
    url: str,
    page: Page,
    ctx: Context,
    url_for: Callable[[object], str],
    *,
    is_image: bool,
) -> str:
    if not url:
        return url

    label = page.source.relative_to(ctx.root).as_posix()

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()

    if scheme or url.startswith("//"):
        if scheme and scheme not in ALLOWED_URL_SCHEMES:
            ctx.warnings.append(f"{label}: unsupported link scheme: {url}")
        return url

    if not parsed.path:
        return url

    raw_path = unquote(parsed.path)
    if raw_path.startswith("/"):
        base = ctx.root
        raw_path = raw_path.lstrip("/")
    else:
        base = page.source.parent

    target = (base / raw_path).resolve()

    try:
        target.relative_to(ctx.root)
    except ValueError:
        ctx.warnings.append(f"{label}: path escapes source directory: {url}")
        return url

    if target.is_dir():
        ctx.warnings.append(f"{label}: link points to a directory: {url}")
        return url

    if not target.is_file():
        ctx.warnings.append(f"{label}: broken link: {url}")
        return url

    if target.suffix.lower() in MARKDOWN_SUFFIXES:
        if is_image:
            ctx.warnings.append(f"{label}: image points to Markdown: {url}")
            return url

        target_page = ctx.pages_by_source.get(target)
        if target_page is None:
            ctx.warnings.append(f"{label}: broken link: {url}")
            return url

        new_path = url_for(target_page.output)
        return urlunsplit(("", "", new_path, parsed.query, parsed.fragment))

    ctx.copy_files.add(target)
    new_path = url_for(target.relative_to(ctx.root).as_posix())
    return urlunsplit(("", "", new_path, parsed.query, parsed.fragment))


def rewrite_links(page: Page, ctx: Context) -> None:
    url_for = make_url_for(ctx.base, page.output)

    for link in find_all(page.root, Link):
        link.url = resolve_url(link.url, page, ctx, url_for, is_image=False)

    for image in find_all(page.root, Image):
        image.url = resolve_url(image.url, page, ctx, url_for, is_image=True)


def build_environment(root: Path) -> Environment:
    return Environment(
        loader=TemplateLoader(root),
        autoescape=select_autoescape(["html"]),
        keep_trailing_newline=True,
    )


def render_page(
    root: Section,
    page: Page,
    env: Environment,
    ctx: Context,
    wen: Wenmode,
) -> str:
    template_path = nearest_template(ctx.root, page.source.parent)

    if template_path is None:
        raise BuildError(
            f"{page.source.relative_to(ctx.root).as_posix()}: "
            f"missing {TEMPLATE_NAME}"
        )

    template = env.get_template(template_path.relative_to(ctx.root).as_posix())

    url_for = make_url_for(ctx.base, page.output)

    styles = [
        url_for(path.relative_to(ctx.root).as_posix())
        for path in style_files(ctx.root, page.source.parent)
    ]

    content = wen.render_node(page.root)

    return template.render(
        root=root,
        section=page.section,
        page=page,
        content=Markup(content),
        styles=styles,
        url_for=url_for,
    )


def copy_styles(source: Path, output: Path) -> None:
    for file in iter_source_files(source, output):
        if file.name != STYLE_NAME:
            continue

        dest = output / file.relative_to(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file, dest)


def copy_linked_files(source: Path, output: Path, files: set[Path]) -> None:
    for target in sorted(files):
        rel = target.relative_to(source)
        dest = output / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, dest)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Generate a static HTML site from a folder tree of Markdown files."
        )
    )
    parser.add_argument(
        "source",
        nargs="?",
        default=".",
        help="source folder (default: .)",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="output",
        help="output folder (default: output)",
    )
    parser.add_argument(
        "--base-url",
        default="",
        help="prefix for absolute URLs",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="delete the output folder before generating",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit with status 1 when warnings are found",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    source = Path(args.source).resolve()
    output = Path(args.output).resolve()

    if not source.is_dir():
        print(f"error: source directory not found: {source}", file=sys.stderr)
        return 2

    if source == output:
        print(
            "error: source and output directories must be different",
            file=sys.stderr,
        )
        return 2

    try:
        source.relative_to(output)
    except ValueError:
        pass
    else:
        print(
            "error: source directory must not be inside the output directory",
            file=sys.stderr,
        )
        return 2

    if output.exists() and not output.is_dir():
        print(f"error: output path is not a directory: {output}", file=sys.stderr)
        return 2

    if args.base_url and not (args.base_url.startswith("/") or "://" in args.base_url):
        print(
            "error: --base-url must start with / or be an absolute URL",
            file=sys.stderr,
        )
        return 2

    if args.clean and output.exists():
        shutil.rmtree(output)

    output.mkdir(parents=True, exist_ok=True)

    wen = build_wenmode(unsafe_html=False)

    try:
        result = build_site(source, output, wen)
        validate(result, source)
    except BuildError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (OSError, UnicodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    root = result.root

    ctx = Context(
        root=source,
        pages_by_source=result.pages_by_source,
        warnings=[],
        base=args.base_url,
        copy_files=set(),
    )

    for page in result.all_pages:
        rewrite_links(page, ctx)

    try:
        copy_styles(source, output)
        copy_linked_files(source, output, ctx.copy_files)
    except (OSError, UnicodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    env = build_environment(source)

    try:
        for page in result.all_pages:
            document = render_page(root, page, env, ctx, wen)
            dest = output / page.output
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(document, encoding="utf-8")
    except TemplateError as e:
        print(f"error: template: {e}", file=sys.stderr)
        return 2
    except (OSError, UnicodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    print(f"Generated {len(result.all_pages)} page(s) in {output}")

    if ctx.warnings:
        print(f"\nWarnings ({len(ctx.warnings)}):", file=sys.stderr)
        for warning in ctx.warnings:
            print(f"  - {warning}", file=sys.stderr)
        if args.strict:
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
