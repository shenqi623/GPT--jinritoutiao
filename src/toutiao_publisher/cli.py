from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich import print as rprint

from toutiao_publisher.core.article_dir import ArticleBundle, load_article_dir
from toutiao_publisher.core.article_status import (
    STATUS_FILENAME,
    check_first_publish_wait,
    load_status,
    mark_toutiao_published,
)
from toutiao_publisher.core.baijiahao import publish_article_dir as bjh_publish
from toutiao_publisher.core.config import (
    AppConfig,
    BaijiahaoConfig,
    config_path,
    load_config,
    save_config,
)
from toutiao_publisher.core.long_publish import (
    LONG_PUBLISH_JSON,
    extract_article_id,
    load_long_publish,
    save_long_publish,
)
from toutiao_publisher.core.publisher import ToutiaoPublisher
from toutiao_publisher.core.weitoutiao import WeitoutiaoPublisher
from toutiao_publisher.models import ArticlePayload, PublishMode

app = typer.Typer(
    name="toutiao",
    help="头条长文 + 微头条 + 百家号。文章包含「长文」「微头条」目录。",
    add_completion=False,
    no_args_is_help=True,
)
config_app = typer.Typer(help="项目配置 toutiao.config.toml")
long_app = typer.Typer(help="长文（图文）单独草稿/发布")
wtt_app = typer.Typer(help="微头条单独草稿/发布（可读长文链接绑定）")
both_app = typer.Typer(help="先发长文再发微头条并绑定链接")
bjh_app = typer.Typer(help="百家号发布（官方 API，默认校验头条已满 72 小时）")
app.add_typer(config_app, name="config")
app.add_typer(long_app, name="long")
app.add_typer(wtt_app, name="wtt")
app.add_typer(both_app, name="both")
app.add_typer(bjh_app, name="bjh")


def _parse_bool_opt(value: Optional[str]) -> Optional[bool]:
    if value is None:
        return None
    v = value.strip().lower()
    if v in {"1", "true", "yes", "y", "on"}:
        return True
    if v in {"0", "false", "no", "n", "off"}:
        return False
    raise typer.BadParameter("请使用 true/false")


def _strip_leading_title(body: str, title: str, fmt: str) -> str:
    if fmt != "markdown":
        return body
    lines = body.splitlines()
    if not lines:
        return body
    start = 0
    if lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                start = i + 1
                break
    i = start
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].lstrip().startswith("#"):
        heading = lines[i].lstrip("#").strip()
        if heading == title:
            rest = lines[:start] + lines[i + 1 :]
            return "\n".join(rest).lstrip("\n")
    return body


def _build_long_payload(
    article_dir: Path,
    title: Optional[str],
    keep_open: Optional[bool],
    mode: PublishMode,
) -> tuple[ArticlePayload, ArticleBundle]:
    cfg = load_config()
    bundle = load_article_dir(article_dir, cfg, title_override=title)
    body = bundle.content_file.read_text(encoding="utf-8")
    body = _strip_leading_title(body, bundle.title, bundle.content_format)
    n_covers = len(bundle.cover_images)
    decls = cfg.to_declarations(n_covers=n_covers)
    # 长文绝不自动同步微头条
    decls.sync_weitoutiao = False
    payload = ArticlePayload(
        title=bundle.title,
        content=body,
        content_format=bundle.content_format,
        cover_images=bundle.cover_images,
        article_dir=bundle.directory,
        declarations=decls,
        mode=mode,
        keep_browser_open=cfg.keep_open if keep_open is None else keep_open,
    )
    return payload, bundle


def _print_long_info(payload: ArticlePayload, bundle) -> None:
    info = {
        "title": payload.title,
        "package_root": str(bundle.root_dir),
        "long_dir": str(bundle.directory),
        "content_file": str(bundle.content_file),
        "covers": [str(p) for p in payload.cover_images],
        "declarations": payload.declarations.model_dump(mode="json"),
        "mode": payload.mode.value,
        "sync_weitoutiao": False,
    }
    if bundle.weitoutiao:
        w = bundle.weitoutiao
        info["weitoutiao_ready"] = {
            "body_file": str(w.body_file),
            "images": len(w.images),
            "chars": len(w.body_text),
        }
    rprint(info)


def _save_long_markers(bundle, payload: ArticlePayload, result: dict) -> dict:
    """正式发布后：根目录 publish_status + 长文目录 long_publish。"""
    article_url = (result.get("article_url") or "").strip()
    if not article_url.startswith("http"):
        # 有时 url 字段是管理页，不算文章链
        candidate = (result.get("url") or "").strip()
        if "toutiao.com" in candidate and (
            "/article/" in candidate or "/a/" in candidate or "/i" in candidate
        ):
            article_url = candidate

    record = save_long_publish(
        bundle.directory,
        title=payload.title,
        url=article_url,
        mode="publish",
        article_id=extract_article_id(article_url),
    )
    marker = mark_toutiao_published(
        bundle.root_dir,
        title=payload.title,
        mode="publish",
    )
    result["long_publish"] = str(bundle.directory / LONG_PUBLISH_JSON)
    result["publish_status"] = str(marker)
    result["article_url"] = record.url or None
    rprint(f"已写入长文发布记录: {result['long_publish']}")
    if record.url:
        rprint(f"长文链接: {record.url}")
    else:
        rprint(
            "[yellow]长文链接为空[/yellow]："
            f"请执行 toutiao long mark \"{bundle.root_dir}\" --url <文章链接>"
        )
    rprint(f"已写入根目录时间标记: {marker}")
    return result


def _run_long(
    mode: PublishMode,
    article_dir: Path,
    title: Optional[str],
    profile: Optional[Path],
    keep_open: Optional[bool],
) -> dict:
    payload, bundle = _build_long_payload(article_dir, title, keep_open, mode)
    _print_long_info(payload, bundle)
    pub = ToutiaoPublisher(profile_dir=profile)
    result = pub.submit(payload)
    if mode == PublishMode.PUBLISH and result.get("ok"):
        result = _save_long_markers(bundle, payload, result)
    rprint(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def _run_wtt(
    mode: PublishMode,
    article_dir: Path,
    profile: Optional[Path],
    keep_open: Optional[bool],
    bind_url: Optional[str],
    no_bind: bool,
) -> dict:
    cfg = load_config()
    bundle = load_article_dir(article_dir, cfg)
    if not bundle.weitoutiao:
        raise typer.BadParameter(
            f"未找到「微头条」目录或正文。期望: {bundle.root_dir / '微头条' / '微头条正文.txt'}"
        )
    w = bundle.weitoutiao
    record = load_long_publish(bundle.directory)
    url = (bind_url or "").strip()
    if not url and record and record.has_url():
        url = record.url
    title_for_bind = (record.title if record else "") or bundle.title

    if mode == PublishMode.PUBLISH and not no_bind and not url:
        rprint(
            "[yellow]未找到长文链接[/yellow]："
            f"请先 toutiao long publish，或 toutiao long mark --url；"
            f"也可加 --no-bind 仅发微头条。缺少文件: {bundle.directory / LONG_PUBLISH_JSON}"
        )

    info = {
        "mode": mode.value,
        "wtt_body": str(w.body_file),
        "wtt_images": [str(p) for p in w.images],
        "chars": len(w.body_text),
        "bind_url": url or None,
        "long_record": str(bundle.directory / LONG_PUBLISH_JSON),
    }
    rprint(info)

    keep = cfg.keep_open if keep_open is None else keep_open
    pub = WeitoutiaoPublisher(profile_dir=profile)
    result = pub.submit(
        body=w.body_text,
        images=w.images,
        mode=mode,
        bind_url="" if no_bind else url,
        bind_title=title_for_bind,
        bind_in_comment=not no_bind and bool(url),
        keep_browser_open=keep,
    )
    rprint(json.dumps(result, ensure_ascii=False, indent=2))
    return result


# ---------- config ----------


@config_app.command("show")
def config_show() -> None:
    cfg = load_config()
    rprint(f"配置文件: {config_path()}")
    dumped = cfg.model_dump()
    if dumped.get("baijiahao", {}).get("app_token"):
        dumped["baijiahao"]["app_token"] = "***"
    rprint(dumped)


@config_app.command("init")
def config_init(
    force: bool = typer.Option(False, "--force", help="已存在时覆盖"),
) -> None:
    path = config_path()
    if path.exists() and not force:
        rprint(f"已存在: {path}")
        raise typer.Exit(0)
    old = load_config() if path.exists() else AppConfig()
    cfg = AppConfig()
    if force and old.baijiahao.app_id:
        cfg.baijiahao = old.baijiahao
    path = save_config(cfg)
    rprint(f"已写入: {path}")


@config_app.command("set")
def config_set(
    cover_mode: Optional[str] = typer.Option(None, "--cover-mode"),
    ad: Optional[str] = typer.Option(None, "--ad"),
    toutiao_first: Optional[str] = typer.Option(None, "--toutiao-first"),
    sync_weitoutiao: Optional[str] = typer.Option(None, "--sync-weitoutiao"),
    work_claims: Optional[str] = typer.Option(None, "--work-claims"),
    keep_open: Optional[str] = typer.Option(None, "--keep-open"),
    bjh_app_id: Optional[str] = typer.Option(None, "--bjh-app-id"),
    bjh_app_token: Optional[str] = typer.Option(None, "--bjh-app-token"),
    bjh_wait_hours: Optional[int] = typer.Option(None, "--bjh-wait-hours"),
    bjh_origin_template: Optional[str] = typer.Option(None, "--bjh-origin-template"),
) -> None:
    cfg = load_config()
    data = cfg.model_dump()
    if cover_mode is not None:
        data["cover_mode"] = cover_mode
    if ad is not None:
        data["ad"] = _parse_bool_opt(ad)
    if toutiao_first is not None:
        data["toutiao_first"] = _parse_bool_opt(toutiao_first)
    if sync_weitoutiao is not None:
        data["sync_weitoutiao"] = _parse_bool_opt(sync_weitoutiao)
    if work_claims is not None:
        data["work_claims"] = [x.strip() for x in work_claims.split(",") if x.strip()]
    if keep_open is not None:
        data["keep_open"] = bool(_parse_bool_opt(keep_open))
    bjh = data.setdefault("baijiahao", BaijiahaoConfig().model_dump())
    if bjh_app_id is not None:
        bjh["app_id"] = bjh_app_id
    if bjh_app_token is not None:
        bjh["app_token"] = bjh_app_token
    if bjh_wait_hours is not None:
        bjh["first_publish_wait_hours"] = bjh_wait_hours
    if bjh_origin_template is not None:
        bjh["origin_url_template"] = bjh_origin_template
    path = save_config(AppConfig.model_validate(data))
    rprint(f"已更新: {path}")


# ---------- login / status ----------


@app.command("login")
def login_cmd(
    timeout: int = typer.Option(300),
    profile: Optional[Path] = typer.Option(None),
) -> None:
    pub = ToutiaoPublisher(profile_dir=profile)
    status = pub.login(timeout_sec=timeout)
    rprint(status.model_dump())
    raise typer.Exit(code=0 if status.logged_in else 1)


@app.command("status")
def status_cmd(profile: Optional[Path] = typer.Option(None)) -> None:
    pub = ToutiaoPublisher(profile_dir=profile)
    status = pub.status()
    rprint(status.model_dump())
    raise typer.Exit(code=0 if status.logged_in else 1)


# ---------- long ----------


@long_app.command("draft")
def long_draft_cmd(
    article_dir: Path = typer.Argument(..., help="文章包根目录或「长文」目录"),
    title: Optional[str] = typer.Option(None, "--title", "-t"),
    profile: Optional[Path] = typer.Option(None),
    keep_open: Optional[bool] = typer.Option(None, "--keep-open/--no-keep-open"),
) -> None:
    """只填长文草稿，不写发布记录。"""
    _run_long(PublishMode.DRAFT, article_dir, title, profile, keep_open)


@long_app.command("publish")
def long_publish_cmd(
    article_dir: Path = typer.Argument(..., help="文章包根目录或「长文」目录"),
    title: Optional[str] = typer.Option(None, "--title", "-t"),
    profile: Optional[Path] = typer.Option(None),
    keep_open: Optional[bool] = typer.Option(None, "--keep-open/--no-keep-open"),
    yes: bool = typer.Option(False, "--yes", "-y", help="确认正式发布"),
) -> None:
    """发布长文；成功后在「长文」目录写入 long_publish.json（链接+日期）。"""
    if not yes:
        raise typer.BadParameter("正式发布必须加 --yes 确认")
    _run_long(PublishMode.PUBLISH, article_dir, title, profile, keep_open)


@long_app.command("mark")
def long_mark_cmd(
    article_dir: Path = typer.Argument(..., help="文章包根目录或「长文」目录"),
    url: str = typer.Option(..., "--url", help="已发布长文的可访问链接"),
    title: Optional[str] = typer.Option(None, "--title", "-t"),
) -> None:
    """长文已手动发布时：补写 long_publish.json，供微头条绑定。"""
    cfg = load_config()
    bundle = load_article_dir(article_dir, cfg, title_override=title)
    if not url.startswith("http"):
        raise typer.BadParameter("url 必须以 http 开头")
    record = save_long_publish(
        bundle.directory,
        title=bundle.title,
        url=url,
        mode="manual",
        article_id=extract_article_id(url),
    )
    mark_toutiao_published(bundle.root_dir, title=bundle.title, mode="manual")
    rprint(f"已写入: {bundle.directory / LONG_PUBLISH_JSON}")
    rprint(record.model_dump())


@long_app.command("show")
def long_show_cmd(
    article_dir: Path = typer.Argument(..., help="文章包根目录或「长文」目录"),
) -> None:
    """查看长文发布记录。"""
    cfg = load_config()
    bundle = load_article_dir(article_dir, cfg)
    record = load_long_publish(bundle.directory)
    path = bundle.directory / LONG_PUBLISH_JSON
    if not record:
        rprint({"ok": False, "path": str(path), "message": "尚无长文发布记录"})
        raise typer.Exit(1)
    rprint({"ok": True, "path": str(path), "record": record.model_dump()})


# ---------- wtt ----------


@wtt_app.command("draft")
def wtt_draft_cmd(
    article_dir: Path = typer.Argument(..., help="文章包根目录"),
    profile: Optional[Path] = typer.Option(None),
    keep_open: Optional[bool] = typer.Option(None, "--keep-open/--no-keep-open"),
    bind_url: Optional[str] = typer.Option(None, "--bind-url", help="覆盖长文链接"),
    no_bind: bool = typer.Option(False, "--no-bind", help="不绑定长文"),
) -> None:
    """填写微头条草稿（不发布）。"""
    _run_wtt(PublishMode.DRAFT, article_dir, profile, keep_open, bind_url, no_bind)


@wtt_app.command("publish")
def wtt_publish_cmd(
    article_dir: Path = typer.Argument(..., help="文章包根目录"),
    profile: Optional[Path] = typer.Option(None),
    keep_open: Optional[bool] = typer.Option(None, "--keep-open/--no-keep-open"),
    bind_url: Optional[str] = typer.Option(None, "--bind-url", help="覆盖长文链接"),
    no_bind: bool = typer.Option(False, "--no-bind", help="不绑定长文链接"),
    yes: bool = typer.Option(False, "--yes", "-y", help="确认正式发布"),
) -> None:
    """发布微头条；默认读取「长文/long_publish.json」在评论区绑定长文链接。"""
    if not yes:
        raise typer.BadParameter("正式发布必须加 --yes 确认")
    _run_wtt(PublishMode.PUBLISH, article_dir, profile, keep_open, bind_url, no_bind)


@wtt_app.command("bind")
def wtt_bind_cmd(
    article_dir: Path = typer.Argument(..., help="文章包根目录"),
    profile: Optional[Path] = typer.Option(None),
    keep_open: Optional[bool] = typer.Option(None, "--keep-open/--no-keep-open"),
    bind_url: Optional[str] = typer.Option(None, "--bind-url", help="覆盖长文链接"),
) -> None:
    """审核通过后补绑：在最新微头条评论区写入 long_publish.json 中的长文链接。"""
    cfg = load_config()
    bundle = load_article_dir(article_dir, cfg)
    record = load_long_publish(bundle.directory)
    url = (bind_url or "").strip()
    if not url and record and record.has_url():
        url = record.url
    if not url:
        raise typer.BadParameter(
            f"没有长文链接。请先 long mark/publish，或传 --bind-url。缺少: {bundle.directory / LONG_PUBLISH_JSON}"
        )
    title_for_bind = (record.title if record else "") or bundle.title
    keep = cfg.keep_open if keep_open is None else keep_open
    pub = WeitoutiaoPublisher(profile_dir=profile)
    result = pub.bind_long_article_comment(
        bind_url=url,
        bind_title=title_for_bind,
        keep_browser_open=keep,
    )
    rprint(result)
    raise typer.Exit(code=0 if result.get("ok") else 1)

# ---------- both ----------


@both_app.command("publish")
def both_publish_cmd(
    article_dir: Path = typer.Argument(..., help="文章包根目录"),
    title: Optional[str] = typer.Option(None, "--title", "-t"),
    profile: Optional[Path] = typer.Option(None),
    keep_open: Optional[bool] = typer.Option(None, "--keep-open/--no-keep-open"),
    yes: bool = typer.Option(False, "--yes", "-y", help="确认正式发布"),
) -> None:
    """先发长文并写入链接文件，再发微头条并在评论区绑定长文。"""
    if not yes:
        raise typer.BadParameter("正式发布必须加 --yes 确认")

    rprint("[bold]① 发布长文[/bold]")
    long_result = _run_long(PublishMode.PUBLISH, article_dir, title, profile, False)
    if not long_result.get("ok"):
        raise typer.Exit(1)

    cfg = load_config()
    bundle = load_article_dir(article_dir, cfg, title_override=title)
    record = load_long_publish(bundle.directory)
    if not record or not record.has_url():
        rprint(
            "[red]长文链接未写入，中止微头条发布。[/red] "
            "请用 toutiao long mark --url 补链接后执行 toutiao wtt publish -y"
        )
        raise typer.Exit(1)

    rprint("[bold]② 发布微头条并绑定长文[/bold]")
    # both 流程末尾再 keep_open
    _run_wtt(
        PublishMode.PUBLISH,
        article_dir,
        profile,
        keep_open,
        bind_url=record.url,
        no_bind=False,
    )


# ---------- 兼容旧命令 ----------


@app.command("draft")
def draft_cmd(
    article_dir: Path = typer.Argument(..., help="文章文件夹"),
    title: Optional[str] = typer.Option(None, "--title", "-t"),
    profile: Optional[Path] = typer.Option(None),
    keep_open: Optional[bool] = typer.Option(None, "--keep-open/--no-keep-open"),
) -> None:
    """[兼容] 等同 toutiao long draft。"""
    long_draft_cmd(article_dir, title, profile, keep_open)


@app.command("publish")
def publish_cmd(
    article_dir: Path = typer.Argument(..., help="文章文件夹"),
    title: Optional[str] = typer.Option(None, "--title", "-t"),
    profile: Optional[Path] = typer.Option(None),
    keep_open: Optional[bool] = typer.Option(None, "--keep-open/--no-keep-open"),
    yes: bool = typer.Option(False, "--yes", "-y", help="确认正式发布"),
) -> None:
    """[兼容] 等同 toutiao long publish。"""
    long_publish_cmd(article_dir, title, profile, keep_open, yes)


@app.command("mark")
def mark_cmd(
    article_dir: Path = typer.Argument(..., help="文章文件夹"),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="可选标题记录"),
    url: Optional[str] = typer.Option(None, "--url", help="长文链接（推荐）"),
) -> None:
    """手动标记已发布；有 --url 时写入 long_publish.json。"""
    cfg = load_config()
    try:
        bundle = load_article_dir(article_dir, cfg, title_override=title)
        t = bundle.title
        long_dir = bundle.directory
        root = bundle.root_dir
    except Exception:
        t = title or article_dir.name
        long_dir = article_dir
        root = article_dir
    if url:
        save_long_publish(
            long_dir, title=t, url=url, mode="manual", article_id=extract_article_id(url)
        )
        rprint(f"已写入长文记录: {long_dir / LONG_PUBLISH_JSON}")
    path = mark_toutiao_published(root, title=t, mode="manual")
    rprint(f"已写入: {path}")
    rprint(load_status(root).model_dump())


@app.command("wait-status")
def wait_status_cmd(
    article_dir: Path = typer.Argument(..., help="文章文件夹"),
) -> None:
    """查看距头条发布是否已满配置的等待小时数（默认 72）。"""
    cfg = load_config()
    hours = cfg.baijiahao.first_publish_wait_hours
    try:
        bundle = load_article_dir(article_dir, cfg)
        root = bundle.root_dir
    except Exception:
        root = article_dir
    ok, msg = check_first_publish_wait(root, hours)
    rprint({"ok": ok, "message": msg, "status_file": str(root / STATUS_FILENAME)})
    rprint(load_status(root).model_dump())
    raise typer.Exit(code=0 if ok else 1)


# ---------- bjh ----------


@bjh_app.command("publish")
def bjh_publish_cmd(
    article_dir: Path = typer.Argument(..., help="文章文件夹"),
    title: Optional[str] = typer.Option(None, "--title", "-t"),
    force: bool = typer.Option(
        False,
        "--force",
        help="跳过 72 小时校验（会破坏头条首发规则，慎用）",
    ),
) -> None:
    """百家号：读同一文件夹发图文；默认要求头条发布标记已满 72 小时。"""
    try:
        result = bjh_publish(article_dir, title=title, force=force)
    except Exception as e:
        rprint(f"[red]失败[/red]: {e}")
        raise typer.Exit(code=1)
    rprint(json.dumps(result, ensure_ascii=False, indent=2))


@bjh_app.command("check")
def bjh_check_cmd(article_dir: Path = typer.Argument(...)) -> None:
    """仅检查是否已满 72 小时，不发布。"""
    wait_status_cmd(article_dir)


if __name__ == "__main__":
    app()
