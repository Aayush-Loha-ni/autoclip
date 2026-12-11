"""Load and validate shipping + user-installed HTML packaging templates.

Built-in templates live under ``backend/assets/templates/<id>/``.
User-installed / hot-updated templates live under ``<data_dir>/templates/<id>/``.

Invalid built-in templates raise at import time. Invalid user-installed folders
are logged and skipped so a corrupted download never breaks app startup.
"""
from __future__ import annotations

import html
from html import unescape as _html_unescape
import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import ValidationError

from backend.core.path_utils import get_data_directory
from backend.services.studio.templates.spec import (
    BUILTIN_TEMPLATE_IDS,
    HTML_TEMPLATE_IDS,
    TemplateSpec,
    is_valid_template_slug,
)

logger = logging.getLogger(__name__)

ASSET_ROOT = Path(__file__).resolve().parents[3] / 'assets' / 'templates'
PAGE_FILES = ('index.html', 'template.js', 'style.css')
PAGE_HOOKS = ('window.setData', 'window.renderFrame', 'window.occupiedRects')

# Network / runtime-clock / non-deterministic patterns forbidden inside templates.
_FORBIDDEN_SCRIPT_TOKENS = (
    'Date.now',
    'performance.now',
    'fetch(',
    'XMLHttpRequest',
    'WebSocket',
    'importScripts',
    'sendBeacon',
)
_EXTERNAL_URL_RE = re.compile(r'https?://', re.IGNORECASE)
_ALLOWED_XMLNS_RE = re.compile(r'https?://www\.w3\.org/(2000/svg|1999/xlink)\b', re.IGNORECASE)
# Protocol-relative and http(s) @import / url(...) refs (relative refs stay allowed).
# Slash-less / single-slash https: refs too ("https:evil/x", "https:/evil/x"):
# browsers resolve both against an http(s) base (WHATWG special schemes).
# Bare "https:" with no following host/path chars is not flagged (no host
# to reach; browsers treat it as invalid/same-page), while single-slash
# "https:/x" IS flagged conservatively (WHATWG resolves it to https://x).
_CSS_EXTERNAL_REF_SCHEME = r'(?:https?:)?//|https?:(?:/(?![/])|(?![/\s\"\'\)]))'
_EXTERNAL_CSS_REF_RE = re.compile(
    r'(?:@import[^;]*(?:url\(\s*[\'"]?\s*(?:' + _CSS_EXTERNAL_REF_SCHEME + r')'
    r'|[\'"]\s*(?:' + _CSS_EXTERNAL_REF_SCHEME + r'))'
    r'|url\(\s*[\'"]?\s*(?:' + _CSS_EXTERNAL_REF_SCHEME + r'))', re.IGNORECASE)
# String-form absolute @import ("/abs.css"); the protocol-relative string
# form ('//host/x.css') is already covered by _EXTERNAL_CSS_REF_RE above.
# \s* (not \s+): browsers tokenize `@import"/x.css";` as a valid import too.
_ABSOLUTE_CSS_IMPORT_RE = re.compile(
    r"@import(?:\s|(?s:/\*.*?\*/))*['\"]/(?![/])", re.IGNORECASE)
# Root-relative url(/...) inside an @import (relative url(../x) stays allowed).
_ROOT_RELATIVE_IMPORT_URL_RE = re.compile(
    r"@import[^;]*url\(\s*['\"]?\s*/", re.IGNORECASE)
# Protocol-relative src=/href=/srcset=/poster=/action=/data= refs in HTML
# (no scheme for _EXTERNAL_URL_RE to catch).
_PROTOCOL_RELATIVE_ATTR_RE = re.compile(
    r"\b(?:imagesrcset|srcset|src|href|poster|action|data)\s*=\s*['\"]?\s*//", re.IGNORECASE)
# Later srcset/imagesrcset candidate: <img srcset="/a.png 1x, //evil/y.png 2x">.
# Unquoted form too: the value token runs to whitespace or '>'.
_SRCSET_LATER_CANDIDATE_RE = re.compile(
    r"\b(?:imagesrcset|srcset)\s*=\s*(?:\"[^\"]*,\s*(?://|https?:(?:/(?![/])|(?![/\s\"',])))"
    r"|'[^']*,\s*(?://|https?:(?:/(?![/])|(?![/\s\"',])))"
    r"|[^\s>\"']*,\s*(?://|https?:(?:/(?![/])|(?![/\s\"',]))))",
    re.IGNORECASE)
# Inline handlers (onclick=...); (?<![\w-]) keeps data-on*= / x-on*= attrs out.
_INLINE_HANDLER_RE = re.compile(r"(?<![\w-])on\w+\s*=", re.IGNORECASE)
# <meta http-equiv="refresh" content="0;url=//evil/x">. Searched only inside
# actual <meta ...> tags (see _html_external_ref) so a content= attribute on
# any other element cannot false-positive. The refresh URL may itself be
# quoted: url='//evil/x' or url="//evil/x".
_META_REFRESH_RE = re.compile(
    r"(?<![\w-])content\s*=\s*(?:\"[^\"]*?|'[^']*?|[^\s>]*?)url\s*=\s*[\"']?\s*"
    r"(?://|https?:(?:/(?![/])|(?![/\s\"'])))", re.IGNORECASE)
_META_TAG_RE = re.compile(r"<meta\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*>", re.IGNORECASE)
# Slash-less / single-slash special-scheme attr values ("https:evil/x" and
# "https:/evil/x" both resolve against an http(s)/file base; the normal
# "https://..." form is left to _EXTERNAL_URL_RE). Anchored at the attr
# value start so prose text like https:foo in body text/comments does not flag.
_SLASHLESS_SCHEME_ATTR_RE = re.compile(
    r"(?<![\w-])(?:imagesrcset|srcset|src|href|poster|action|data|content)"
    r"\s*=\s*[\"']?\s*https?:(?:/(?![/])|(?![/\s\"']))", re.IGNORECASE)
_STYLE_BODY_RE = re.compile(r'<style[^>]*>(.*?)</style>', re.IGNORECASE | re.DOTALL)
# Unquoted style= runs to whitespace or '>' (third alternative).
_INLINE_STYLE_ATTR_RE = re.compile(
    r"(?<![\w-])style\s*=\s*\"([^\"]*)\"|(?<![\w-])style\s*=\s*'([^']*)'"
    r"|(?<![\w-])style\s*=\s*([^\s>]+)",
    re.IGNORECASE | re.DOTALL)


class TemplateRegistryError(RuntimeError):
    """One or more template folders failed validation."""


@dataclass(frozen=True)
class LoadedTemplate:
    spec: TemplateSpec
    root: Path
    source: Literal['builtin', 'installed']
    installed_meta: dict | None = None


_USER_TEMPLATES_ROOT_OVERRIDE: ContextVar[Path | None] = ContextVar(
    'autoclip_user_templates_root_override',
    default=None,
)


def user_templates_root() -> Path:
    """User-installed template directory under the isolated app data directory."""
    override = _USER_TEMPLATES_ROOT_OVERRIDE.get()
    if override is not None:
        return override
    return get_data_directory() / 'templates'


@contextmanager
def override_user_templates_root(root: Path):
    """Thread- and task-local override of `user_templates_root()` (safe under concurrency)."""
    token = _USER_TEMPLATES_ROOT_OVERRIDE.set(root)
    try:
        yield root
    finally:
        _USER_TEMPLATES_ROOT_OVERRIDE.reset(token)


def _strip_allowed_xmlns(text: str) -> str:
    return _ALLOWED_XMLNS_RE.sub('', text)


_CSS_ESCAPE_RE = re.compile(r"\\(?:(\r\n|[\n\r\f])|([0-9a-fA-F]{1,6})(?:\r\n|[ \t\r\n\f])?|([\s\S]))")
# Scanner-only stricter variant: also read hex escapes as <=2 digits, so an
# ambiguous escape such as \2fevil (greedy CSS reads U+02FE) cannot smuggle
# a //evil ref past the scan. Shipped templates are verified to still load.
_CSS_SHORT_ESCAPE_RE = re.compile(r"\\(?:(\r\n|[\n\r\f])|([0-9a-fA-F]{1,2})|([\s\S]))")


def _sub_css_escapes(text: str, pattern: re.Pattern) -> str:
    def _repl(match: re.Match) -> str:
        # CSS line continuation: \<newline> (CRLF as one) decodes to nothing.
        if match.group(1) is not None:
            return ""
        hex_part = match.group(2)
        if hex_part is None:
            return match.group(3)
        codepoint = int(hex_part, 16)
        # Spec: 0 / surrogate / out-of-range codepoints decode to U+FFFD
        # (also covers the <=2-digit short pass for cp==0).
        if codepoint == 0 or codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
            return '\ufffd'
        return chr(codepoint)

    return pattern.sub(_repl, text)


def _css_unescape(text: str) -> str:
    # Browsers CSS-decode escapes before resolving refs: \/ -> /, \2f +space
    # -> /. Decode like CSS so escaped refs hit the raw-text regexes too.
    return _sub_css_escapes(text, _CSS_ESCAPE_RE)


def _url_normalized(text: str) -> str:
    # CSS input preprocessing maps NUL to U+FFFD before tokenization, so
    # replace it first: a NUL-led ref (url("<NUL>//evil...")) is a relative
    # path in browsers, not protocol-relative. U+FFFD > 0x20 survives the
    # C0 strips below (unlike \x01, which still strips and flags).
    normalized = text.replace('\x00', '\ufffd')
    # WHATWG URL parsing strips all TAB/LF/CR and trims leading C0/space
    # before resolution, so also scan a normalized copy of each candidate.
    normalized = re.sub(r'[\t\n\r]', '', normalized)
    # Unquoted attr values: C0/space right after '=' (href=\x01https:...)
    # is ignored by the attr patterns' \s* only for ASCII whitespace, so
    # strip [\x00-\x20] after '=' in this copy (href= /local stays /local).
    normalized = re.sub(r'(=)[\x00-\x20]*', r'\1', normalized)
    normalized = re.sub(r'(["\'])[\x00-\x20]+', r'\1', normalized)
    normalized = re.sub(r'(url\(\s*)[\x00-\x20]+', r'\1', normalized, flags=re.IGNORECASE)
    normalized = re.sub(r'(@import\s*)[\x00-\x20]+', r'\1', normalized, flags=re.IGNORECASE)
    # C0 after a comment between @import and its ref also strips.
    return re.sub(r'(@import(?:\s|/\*.*?\*/)*)[\x00-\x20]+', r'\1', normalized, flags=re.IGNORECASE)


def _css_backslash_normalized(text: str) -> str:
    # Scanner copy of CSS-DECODED text (see _css_external_ref): browsers
    # treat backslash as slash for special schemes, so decoded "\/..."
    # (from source "\\/...") becomes "//..." (protocol-relative) while
    # decoded "/local" (from source "\/local") stays single-slash -- the
    # decode already collapsed source "\/", so no placeholder collapse
    # here (it would wrongly turn decoded "\/evil" into "/evil").
    # Map pre-existing NULs to U+FFFD first so a literal NUL cannot become
    # "/" (browsers map NUL to U+FFFD, i.e. relative, not external; FFFD
    # also survives the C0 strips in _url_normalized, like a literal NUL).
    return text.replace('\x00', '\ufffd').replace('\\', '/')


def _css_external_ref(text: str) -> bool:
    def _hit(candidate: str) -> bool:
        normalized = _url_normalized(candidate)
        return bool(_EXTERNAL_CSS_REF_RE.search(candidate)
                    or _EXTERNAL_CSS_REF_RE.search(normalized)
                    or _ABSOLUTE_CSS_IMPORT_RE.search(candidate)
                    or _ABSOLUTE_CSS_IMPORT_RE.search(normalized)
                    or _ROOT_RELATIVE_IMPORT_URL_RE.search(candidate)
                    or _ROOT_RELATIVE_IMPORT_URL_RE.search(normalized))

    if _hit(text) or '\\' not in text:
        return _hit(text)
    # Browsers CSS-decode before URL resolution, and treat backslash as
    # slash for special schemes, so backslash-normalized copies derive
    # ONLY from the decoded texts (spec + short): "\\/evil" decodes to
    # "\/evil" -> "//evil" (blocked), while "\\evil" decodes to "\evil"
    # -> "/evil" root-relative (allowed for url(), still blocked for
    # @import by the root-relative import regexes). bn(raw) is dropped:
    # it would over-block "\\evil" as "//evil".
    unescaped = _css_unescape(text)
    short = _sub_css_escapes(text, _CSS_SHORT_ESCAPE_RE)
    return (_hit(unescaped) or _hit(short)
            or _hit(_css_backslash_normalized(unescaped))
            or _hit(_css_backslash_normalized(short)))


def _inline_css_sources(html_text: str) -> list[str]:
    sources = list(_STYLE_BODY_RE.findall(html_text))
    sources += ["".join(groups) for groups in _INLINE_STYLE_ATTR_RE.findall(html_text)]
    return sources


def _html_external_ref(html_text: str) -> bool:
    # Browsers entity-decode attribute values before CSS/refresh parsing, so
    # also scan an html.unescape() copy: url(&#47;&#47;evil/x) in a style attr
    # and url=&#47;&#47;evil in a meta refresh must not slip past. Unescaping
    # <style> bodies (raw text, not entity-decoded by browsers) can only add
    # false positives; the shipped templates are verified to still load.
    # WHATWG URL parsing strips TAB/LF/CR and leading C0/space from attr
    # values (ht<TAB>tps://, /<TAB>/evil), so scan a normalized copy too.
    unescaped = html.unescape(html_text)
    # Browsers treat backslash as slash for special schemes ("/\evil/x",
    # "https:/\evil/x"), so also scan a backslash-normalized copy.
    backslash_normalized = unescaped.replace('\\', '/')
    # The backslash-normalized copies are for HTML attr seats only: CSS
    # seats scan their own backslash-normalized copies inside
    # _css_external_ref, and feeding them the HTML copy would turn a
    # CSS-escaped "\/" (single slash once decoded) into "//".
    for index, text in enumerate((html_text, unescaped, _url_normalized(unescaped),
                                  backslash_normalized, _url_normalized(backslash_normalized))):
        if (_EXTERNAL_URL_RE.search(_strip_allowed_xmlns(text))
                or _PROTOCOL_RELATIVE_ATTR_RE.search(text)
                or _SRCSET_LATER_CANDIDATE_RE.search(text)
                or _SLASHLESS_SCHEME_ATTR_RE.search(text)
                or any(_META_REFRESH_RE.search(tag) for tag in _META_TAG_RE.findall(text))
                or (index < 3
                    and any(_css_external_ref(css) for css in _inline_css_sources(text)))):
            return True
    return False


def _has_javascript_scheme(html_text: str) -> bool:
    if re.search(r'javascript\s*:', html_text, flags=re.IGNORECASE):
        return True
    # Browsers entity-decode attribute values and strip ASCII tab/newline
    # before URL scheme parsing, so java&#115;cript: / java<TAB>script:
    # must not slip past the plain javascript: scan.
    stripped = html.unescape(html_text).replace('\t', '').replace('\n', '').replace('\r', '')
    return bool(re.search(r'javascript\s*:', stripped, flags=re.IGNORECASE))


def _read_yaml(path: Path) -> dict:
    try:
        loaded = yaml.safe_load(path.read_text(encoding='utf-8'))
    except (OSError, yaml.YAMLError) as error:
        raise TemplateRegistryError(f'{path.parent.name}: 无法读取 template.yaml') from error
    if not isinstance(loaded, dict):
        raise TemplateRegistryError(f'{path.parent.name}: template.yaml 必须是映射')
    return loaded


def _page_contract(folder: Path) -> None:
    missing = [name for name in PAGE_FILES if not (folder / name).is_file()]
    if missing:
        raise TemplateRegistryError(f'{folder.name}: 缺少 {", ".join(missing)}')
    html = (folder / 'index.html').read_text(encoding='utf-8')
    script = (folder / 'template.js').read_text(encoding='utf-8')
    style = (folder / 'style.css').read_text(encoding='utf-8')
    if 'template.js' not in html or 'style.css' not in html:
        raise TemplateRegistryError(f'{folder.name}: index.html 必须引用 template.js 和 style.css')
    absent = [hook for hook in PAGE_HOOKS if hook not in script]
    if absent:
        raise TemplateRegistryError(f'{folder.name}: template.js 缺少 {", ".join(absent)}')
    if 'Date.now' in script or 'performance.now' in script or '@keyframes' in style or 'animation:' in style:
        raise TemplateRegistryError(f'{folder.name}: 画面不能依赖真实时钟或 CSS 动画')
    for token in _FORBIDDEN_SCRIPT_TOKENS:
        if token in script:
            raise TemplateRegistryError(f'{folder.name}: template.js 包含禁止的调用 {token}')
    for body in re.findall(r'<script[^>]*>(.*?)</script>', html, flags=re.IGNORECASE | re.DOTALL):
        for token in _FORBIDDEN_SCRIPT_TOKENS:
            if token in body:
                raise TemplateRegistryError(f'{folder.name}: index.html 内联脚本包含禁止的调用 {token}')
    # Browsers entity-decode index.html attribute values before fetching, so
    # an entity-encoded https:// must not bypass the raw-text scan.
    for filename, content in (('index.html', html), ('template.js', script), ('style.css', style)):
        if _EXTERNAL_URL_RE.search(_strip_allowed_xmlns(content)) or (
                filename == 'index.html'
                and (_EXTERNAL_URL_RE.search(_strip_allowed_xmlns(_html_unescape(content)))
                     or _EXTERNAL_URL_RE.search(_strip_allowed_xmlns(
                         _url_normalized(_html_unescape(content)))
                         or _EXTERNAL_URL_RE.search(_strip_allowed_xmlns(
                             _html_unescape(content).replace('\\', '/')))))):
            raise TemplateRegistryError(f'{folder.name}: {filename} 不能引用外部网络资源')
    # Main style.css gets the same external-ref scan as extra .css files:
    # protocol-relative and http(s) @import / url(...) refs are forbidden
    # (relative @import "foo.css" stays allowed).
    if _css_external_ref(style):
        raise TemplateRegistryError(f'{folder.name}: style.css 不能引用外部网络资源')
    # Inline handlers are forbidden in the main page too, not just extras.
    if _INLINE_HANDLER_RE.search(html) or _has_javascript_scheme(html):
        raise TemplateRegistryError(f'{folder.name}: index.html 包含禁止的调用 inline 事件处理器')
    if _html_external_ref(html):
        raise TemplateRegistryError(f'{folder.name}: index.html 不能引用外部网络资源')
    # Extend the same scan to every other .js/.mjs/.html/.css file the template
    # ships (e.g. back.js/back.html): extra files must not smuggle network
    # calls or external URLs past the page contract. Only the ROOT-level
    # _shared/ is shipped-trusted (served from the app's own assets, never
    # scanned here); a nested _shared/ inside a subfolder is scanned.
    for path in sorted(folder.rglob('*')):
        if not path.is_file() or path.suffix.lower() not in ('.js', '.mjs', '.html', '.css'):
            continue
        rel = path.relative_to(folder)
        if rel.parts[0] == '_shared' or rel.as_posix() in PAGE_FILES:
            continue
        content = path.read_text(encoding='utf-8', errors='replace')
        rel_text = rel.as_posix()
        suffix = path.suffix.lower()
        bodies = [content] if suffix in ('.js', '.mjs') else re.findall(
            r'<script[^>]*>(.*?)</script>', content, flags=re.IGNORECASE | re.DOTALL) if suffix == '.html' else []
        for body in bodies:
            for token in _FORBIDDEN_SCRIPT_TOKENS:
                if token in body:
                    raise TemplateRegistryError(f'{folder.name}: {rel_text} 包含禁止的调用 {token}')
        # Same external-ref scan as main style.css (incl. root-relative
        # @import url(/...)).
        if suffix == '.css' and _css_external_ref(content):
            raise TemplateRegistryError(f'{folder.name}: {rel_text} 不能引用外部网络资源')
        if suffix == '.html' and (
                _INLINE_HANDLER_RE.search(content)
                or _has_javascript_scheme(content)):
            raise TemplateRegistryError(f'{folder.name}: {rel_text} 包含禁止的调用 inline 事件处理器')
        if suffix == '.html' and _html_external_ref(content):
            raise TemplateRegistryError(f'{folder.name}: {rel_text} 不能引用外部网络资源')
        if _EXTERNAL_URL_RE.search(_strip_allowed_xmlns(content)) or (
                suffix == '.html'
                and (_EXTERNAL_URL_RE.search(_strip_allowed_xmlns(_html_unescape(content)))
                     or _EXTERNAL_URL_RE.search(_strip_allowed_xmlns(
                         _url_normalized(_html_unescape(content)))
                         or _EXTERNAL_URL_RE.search(_strip_allowed_xmlns(
                             _html_unescape(content).replace('\\', '/')))))):
            raise TemplateRegistryError(f'{folder.name}: {rel_text} 不能引用外部网络资源')


def load_folder(folder: Path) -> TemplateSpec:
    """Validate one template directory. A failure never returns a partial spec."""
    if not is_valid_template_slug(folder.name):
        raise TemplateRegistryError(f'{folder.name}: 目录名不是合法的模板 slug')
    spec_path = folder / 'template.yaml'
    if not spec_path.is_file():
        raise TemplateRegistryError(f'{folder.name}: 缺少 template.yaml')
    _page_contract(folder)
    try:
        spec = TemplateSpec.model_validate(_read_yaml(spec_path))
    except ValidationError as error:
        raise TemplateRegistryError(f'{folder.name}: 模板配置未通过校验') from error
    if spec.id != folder.name:
        raise TemplateRegistryError(f'{folder.name}: id 与目录名不一致')
    return spec


def load_directory(root: Path, *, require_builtins: bool = False) -> dict[str, TemplateSpec]:
    """Validate every template folder under ``root``. The first failure aborts the load."""
    if not root.is_dir():
        raise TemplateRegistryError(f'模板目录不存在: {root.name}')
    found: dict[str, TemplateSpec] = {}
    for folder in sorted(path for path in root.iterdir() if path.is_dir() and not path.name.startswith(('.', '_'))):
        spec = load_folder(folder)
        found[spec.id] = spec
    if require_builtins and not set(HTML_TEMPLATE_IDS).issubset(found):
        missing = [name for name in HTML_TEMPLATE_IDS if name not in found]
        raise TemplateRegistryError('缺少内置模板目录: ' + '、'.join(missing))
    return found


def load_shipping() -> dict[str, TemplateSpec]:
    return load_directory(ASSET_ROOT, require_builtins=True)


def _read_installed_meta(folder: Path) -> dict | None:
    meta_path = folder / '.installed.json'
    if not meta_path.is_file():
        return None
    try:
        parsed = json.loads(meta_path.read_text(encoding='utf-8'))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _version_tuple(version: str) -> tuple[int, ...]:
    core = (version or '0.0.0').split('-', 1)[0]
    parts: list[int] = []
    for piece in core.split('.'):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def load_user_templates(root: Path | None = None) -> dict[str, LoadedTemplate]:
    """Scan user-installed templates; invalid or unreadable folders are skipped rather than crashing."""
    base = root if root is not None else user_templates_root()
    try:
        if not base.is_dir():
            return {}
        entries = list(base.iterdir())
    except OSError as error:
        logger.warning('Skipping unreadable user templates directory %s: %s', base, error)
        return {}
    folders: list[Path] = []
    for path in entries:
        if path.name.startswith(('.', '_')):
            continue
        try:
            if path.is_dir():
                folders.append(path)
        except OSError as error:
            logger.warning('Skipping unreadable user template entry %s: %s', path.name, error)
    found: dict[str, LoadedTemplate] = {}
    for folder in sorted(folders):
        try:
            spec = load_folder(folder)
        except (TemplateRegistryError, OSError) as error:
            logger.warning('Skipping invalid user template %s: %s', folder.name, error)
            continue
        found[spec.id] = LoadedTemplate(
            spec=spec,
            root=folder,
            source='installed',
            installed_meta=_read_installed_meta(folder),
        )
    return found


TEMPLATES = load_shipping()
_BUILTIN_LOADED: dict[str, LoadedTemplate] = {
    tid: LoadedTemplate(spec=spec, root=ASSET_ROOT / tid, source='builtin')
    for tid, spec in TEMPLATES.items()
}


def all_templates(*, user_root: Path | None = None) -> dict[str, LoadedTemplate]:
    """Merge built-in templates with user-installed templates.

    User-installed templates with a newer package_version may override a built-in
    template of the same id.
    """
    merged = dict(_BUILTIN_LOADED)
    for tid, loaded in load_user_templates(user_root).items():
        existing = merged.get(tid)
        if existing is None:
            merged[tid] = loaded
            continue
        new_v = _version_tuple(loaded.spec.effective_meta().package_version)
        old_v = _version_tuple(existing.spec.effective_meta().package_version)
        if new_v >= old_v:
            merged[tid] = loaded
    return merged


def _ordered_entries(entries: dict[str, LoadedTemplate]) -> list[LoadedTemplate]:
    builtin_rank = {tid: idx for idx, tid in enumerate(BUILTIN_TEMPLATE_IDS)}
    return sorted(
        entries.values(),
        key=lambda item: (
            item.spec.effective_meta().order,
            builtin_rank.get(item.spec.id, 999),
            item.spec.id,
        ),
    )


def list_loaded(*, user_root: Path | None = None) -> list[LoadedTemplate]:
    return _ordered_entries(all_templates(user_root=user_root))


def get_loaded(template_id: str, *, user_root: Path | None = None) -> LoadedTemplate:
    entries = all_templates(user_root=user_root)
    try:
        return entries[template_id]
    except KeyError as error:
        raise TemplateRegistryError(f'未知 HTML 模板: {template_id}') from error


def get(template_id: str, *, user_root: Path | None = None) -> TemplateSpec:
    return get_loaded(template_id, user_root=user_root).spec


def resolve_dir(template_id: str, *, user_root: Path | None = None) -> Path:
    return get_loaded(template_id, user_root=user_root).root


def ids(*, user_root: Path | None = None) -> tuple[str, ...]:
    return tuple(item.spec.id for item in list_loaded(user_root=user_root))


def style_ids(*, user_root: Path | None = None) -> tuple[str, ...]:
    return (*ids(user_root=user_root), 'classic')


def is_html_template(template_id: str | None, *, user_root: Path | None = None) -> bool:
    if not template_id or not isinstance(template_id, str):
        return False
    return template_id in all_templates(user_root=user_root)


def is_valid_style(template_id: str | None, *, user_root: Path | None = None) -> bool:
    if template_id == 'classic':
        return True
    return is_html_template(template_id, user_root=user_root)
