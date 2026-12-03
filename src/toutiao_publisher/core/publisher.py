from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from toutiao_publisher.core import selectors as S
from toutiao_publisher.core.browser import chrome_context
from toutiao_publisher.core.content import clean_image_caption, split_content_blocks
from toutiao_publisher.core.paths import default_debug_dir, default_profile_dir
from toutiao_publisher.models import ArticlePayload, Declarations, PublishMode, SessionStatus


class ToutiaoPublisher:
    def __init__(
        self,
        profile_dir: Optional[Path] = None,
        headless: bool = False,
        debug: bool = True,
    ) -> None:
        self.profile_dir = Path(profile_dir) if profile_dir else default_profile_dir()
        self.headless = headless
        self.debug = debug
        self.debug_dir = default_debug_dir()

    def _shot(self, page: Page, name: str) -> None:
        if not self.debug:
            return
        path = self.debug_dir / f"{int(time.time())}_{name}.png"
        try:
            page.screenshot(path=str(path), full_page=True)
        except Exception:
            pass

    def status(self) -> SessionStatus:
        with chrome_context(self.profile_dir, headless=self.headless) as (_, _, page):
            logged_in, name = self._verify_login(page)
            self._shot(page, "status")
            return SessionStatus(
                logged_in=logged_in,
                account_name=name,
                profile_dir=str(self.profile_dir),
                message="已登录" if logged_in else "未登录，请运行 toutiao login",
            )

    def login(self, timeout_sec: int = 300) -> SessionStatus:
        """打开后台引导登录；已登录则直接确认。"""
        with chrome_context(self.profile_dir, headless=False) as (_, _, page):
            logged_in, name = self.ensure_login_on_page(page, timeout_sec=timeout_sec)
            self._shot(page, "login_ok" if logged_in else "login_failed")
            if logged_in:
                print(f"校验通过。账号：{name or '（未读到昵称）'}")
                try:
                    input("> 确认无误后按回车关闭浏览器… ")
                except EOFError:
                    pass
                return SessionStatus(
                    logged_in=True,
                    account_name=name,
                    profile_dir=str(self.profile_dir),
                    message="登录成功",
                )
            print("校验失败：仍像未登录（可能被跳到登录页）。请重试 toutiao login。")
            try:
                input("> 按回车关闭浏览器… ")
            except EOFError:
                pass
            return SessionStatus(
                logged_in=False,
                account_name=None,
                profile_dir=str(self.profile_dir),
                message="登录校验失败，请重试 toutiao login",
            )

    def ensure_login_on_page(
        self, page: Page, timeout_sec: int = 300
    ) -> tuple[bool, Optional[str]]:
        """在当前浏览器页检测登录；未登录则引导扫码/账密，通过后返回。"""
        logged_in, name = self._verify_login(page, navigate=True)
        if logged_in:
            print(f"已登录：{name or '（未读到昵称）'}")
            return True, name

        print("检测到未登录，自动进入登录流程…")
        self._shot(page, "need_login")
        page.goto(S.HOME_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)
        print("请在打开的 Chrome 窗口中完成登录（扫码或账密）。")
        print("登录完成后，回到本终端按回车继续发布。")
        try:
            input("> 登录完成后按回车继续… ")
        except EOFError:
            print(f"非交互环境，改为自动等待最多 {timeout_sec} 秒…")
            deadline = time.time() + timeout_sec
            while time.time() < deadline:
                logged_in, name = self._verify_login(page, navigate=True)
                if logged_in:
                    print(f"登录成功：{name or '（未读到昵称）'}")
                    return True, name
                page.wait_for_timeout(3000)
            self._shot(page, "login_timeout")
            return False, None

        logged_in, name = self._verify_login(page, navigate=True)
        if logged_in:
            print(f"登录成功：{name or '（未读到昵称）'}")
            return True, name
        self._shot(page, "login_failed")
        return False, None

    def submit(self, payload: ArticlePayload) -> dict:
        with chrome_context(self.profile_dir, headless=self.headless) as (_, context, page):
            logged_in, account = self.ensure_login_on_page(page, timeout_sec=300)
            if not logged_in:
                self._shot(page, "submit_not_logged_in")
                raise RuntimeError("登录失败或超时，无法继续发布。请重试或手动运行：toutiao login")

            page.goto(S.PUBLISH_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(3500)
            self._shot(page, "publish_page")
            if self._is_login_wall(page):
                # 发布页又跳出登录墙：再引导一次
                logged_in, account = self.ensure_login_on_page(page, timeout_sec=300)
                if not logged_in or self._is_login_wall(page):
                    raise RuntimeError("打开发布页时仍未登录，请重试")
                page.goto(S.PUBLISH_URL, wait_until="domcontentloaded")
                page.wait_for_timeout(3500)

            self._fill_title(page, payload.title)
            self._fill_body(page, payload)
            self._close_image_modal(page)
            if payload.declarations.any_set():
                self._apply_declarations(page, payload.declarations)
            cover_mode = (
                payload.declarations.cover_mode.value
                if payload.declarations.cover_mode
                else None
            )
            if cover_mode != "无图" and payload.cover_images:
                self._upload_covers(
                    page,
                    payload.cover_images,
                    three=(cover_mode == "三图" or len(payload.cover_images) >= 3),
                )
            self._close_image_modal(page)

            if payload.mode == PublishMode.DRAFT:
                # 新版页面多为自动保存；有「存草稿」按钮则点，否则等待自动保存提示
                clicked = self._click_by_texts(page, S.SAVE_DRAFT, required=False)
                page.wait_for_timeout(2500 if clicked else 4000)
                self._shot(page, "draft_saved")
                result = {
                    "ok": True,
                    "mode": "draft",
                    "account": account,
                    "title": payload.title,
                    "message": (
                        "已点击存草稿，请在后台草稿箱确认"
                        if clicked
                        else "未找到存草稿按钮，已等待页面自动保存；请在草稿箱确认"
                    ),
                }
            else:
                self._click_by_texts(page, S.PREVIEW_PUBLISH, required=True)
                page.wait_for_timeout(2500)
                self._click_by_texts(page, S.CONFIRM_PUBLISH, required=True)
                page.wait_for_timeout(3000)
                self._shot(page, "published")
                wait_s = S.POST_PUBLISH_WAIT_MS / 1000
                print(f"长文已提交，等待审核/列表刷新 {wait_s:.0f} 秒后再抓取链接…")
                page.wait_for_timeout(S.POST_PUBLISH_WAIT_MS)
                article_url = self._resolve_published_article_url(page, payload.title)
                if not article_url and payload.keep_browser_open:
                    print("未能自动抓取长文链接。可在浏览器复制文章链接后粘贴到下方（直接回车跳过）：")
                    try:
                        pasted = input("> 长文 URL: ").strip()
                    except EOFError:
                        pasted = ""
                    if pasted.startswith("http"):
                        article_url = pasted
                result = {
                    "ok": True,
                    "mode": "publish",
                    "account": account,
                    "title": payload.title,
                    "url": article_url or page.url,
                    "article_url": article_url,
                    "message": (
                        "已发布；已解析长文链接"
                        if article_url
                        else "已尝试发布，但未自动拿到文章链接；可用 toutiao long mark --url 补写"
                    ),
                }

            if payload.keep_browser_open:
                input("浏览器保持打开，确认无误后按回车关闭…")
            return result

    def _resolve_published_article_url(self, page: Page, title: str) -> Optional[str]:
        """发布后尽量拿到可分享的长文链接。"""
        # 1) 当前页上的文章链接
        found = page.evaluate(
            """({ title }) => {
              const anchors = Array.from(document.querySelectorAll('a[href]'));
              const prefer = anchors.map(a => a.href).filter(h =>
                /toutiao\\.com\\/(article|a)\\//.test(h) ||
                /toutiao\\.com\\/i\\d+/.test(h)
              );
              if (prefer.length) return prefer[0];
              // 标题附近
              for (const a of anchors) {
                const t = (a.innerText || '').trim();
                if (title && t.includes(title.slice(0, 8)) && a.href.includes('toutiao.com')) {
                  return a.href;
                }
              }
              return null;
            }""",
            {"title": title},
        )
        if found:
            return str(found).split("?")[0].rstrip("/") + "/"

        # 2) 作品管理列表按标题找
        try:
            page.goto(S.GRAPHIC_MANAGE_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(3500)
            self._shot(page, "graphic_manage_for_url")
            found = page.evaluate(
                """({ title }) => {
                  const want = (title || '').trim();
                  const rows = Array.from(document.querySelectorAll('a, tr, div, li'));
                  for (const el of rows) {
                    const text = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (!want || !text.includes(want.slice(0, Math.min(10, want.length)))) continue;
                    const a = el.closest('a') || el.querySelector('a[href]') || (el.tagName === 'A' ? el : null);
                    if (!a || !a.href) continue;
                    const h = a.href;
                    if (/toutiao\\.com/.test(h) && (/article|\\/i\\d+|item/.test(h))) {
                      return h;
                    }
                  }
                  // 退而求其次：页面上第一条文章站外链
                  for (const a of document.querySelectorAll('a[href]')) {
                    if (/toutiao\\.com\\/(article|a)\\//.test(a.href)) return a.href;
                  }
                  return null;
                }""",
                {"title": title},
            )
            if found:
                return str(found).split("?")[0].rstrip("/") + "/"
        except Exception:
            pass
        return None

    def _is_login_wall(self, page: Page) -> bool:
        url = page.url.lower()
        if any(h in url for h in S.LOGIN_HINTS):
            return True
        # 发布页若未登录，常被重定向或出现登录框
        try:
            body = page.locator("body").inner_text(timeout=2000)
        except Exception:
            body = ""
        if "扫码登录" in body or "手机号登录" in body:
            return True
        if "登录后更精彩" in body or "验证码登录" in body:
            return True
        return False

    def _extract_account_name(self, page: Page) -> Optional[str]:
        try:
            return page.evaluate(
                """() => {
                  const candidates = [
                    ...document.querySelectorAll(
                      '[class*="user-name"], [class*="userName"], [class*="nickname"], [class*="avatar"]'
                    ),
                  ];
                  for (const el of candidates) {
                    const t = (el.innerText || el.textContent || '').trim();
                    if (!t) continue;
                    const line = t.split('\\n').map(s => s.trim()).filter(Boolean)[0];
                    if (
                      line &&
                      line.length >= 1 &&
                      line.length <= 20 &&
                      !line.includes('登录') &&
                      !line.includes('注册')
                    ) {
                      return line;
                    }
                  }
                  return null;
                }"""
            )
        except Exception:
            return None

    def _has_creator_markers(self, page: Page) -> bool:
        url = page.url.lower()
        if "profile_v4" in url or "profile_v3" in url:
            if not self._is_login_wall(page):
                return True
        try:
            body = page.locator("body").inner_text(timeout=2000)
        except Exception:
            return False
        hits = sum(1 for m in S.LOGGED_IN_MARKERS if m in body)
        return hits >= 1 and not self._is_login_wall(page)

    def _verify_login(self, page: Page, navigate: bool = True) -> tuple[bool, Optional[str]]:
        """严格校验：能打开图文发布页且不在登录墙，才算已登录。"""
        if navigate:
            page.goto(S.PUBLISH_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
        if self._is_login_wall(page):
            return False, None
        if not self._has_creator_markers(page):
            # 再探一次首页后台
            if navigate:
                page.goto(S.HOME_URL, wait_until="domcontentloaded")
                page.wait_for_timeout(2000)
                if self._is_login_wall(page) or not self._has_creator_markers(page):
                    return False, None
            else:
                return False, None
        return True, self._extract_account_name(page)

    def _fill_title(self, page: Page, title: str) -> None:
        # 优先按 placeholder
        for ph in S.TITLE_PLACEHOLDERS:
            loc = page.get_by_placeholder(ph)
            if loc.count() > 0:
                loc.first.click()
                loc.first.fill(title)
                return
        # 退化：页面上第一个可见 textbox
        boxes = page.get_by_role("textbox")
        if boxes.count() > 0:
            boxes.first.click()
            boxes.first.fill(title)
            return
        # 再退化：input
        page.locator("input[type='text']").first.fill(title)

    def _get_editor(self, page: Page):
        for sel in S.EDITOR_SELECTORS:
            loc = page.locator(sel)
            if loc.count() > 0:
                return loc.first
        raise RuntimeError("未找到正文编辑器，页面可能已改版")

    def _clear_editor(self, page: Page) -> None:
        page.evaluate(
            """() => {
              const el = document.querySelector('.ProseMirror, [contenteditable="true"]');
              if (!el) throw new Error('editor missing');
              el.focus();
              document.execCommand('selectAll', false, null);
              document.execCommand('delete', false, null);
            }"""
        )

    def _focus_editor_end(self, page: Page) -> None:
        """把光标放到正文末尾，并取消图片节点选中（否则工具栏「图片」常常打不开上传弹窗）。"""
        page.evaluate(
            """() => {
              const el = document.querySelector('.ProseMirror, [contenteditable="true"]');
              if (!el) return;
              el.focus();
              // 取消 img 选中态
              document.querySelectorAll('.ProseMirror img, [contenteditable="true"] img').forEach(img => {
                img.blur && img.blur();
              });
              const sel = window.getSelection();
              if (!sel) return;
              const range = document.createRange();
              range.selectNodeContents(el);
              range.collapse(false);
              sel.removeAllRanges();
              sel.addRange(range);
              // 末尾补一个空段，保证下一张图插在图片后而不是替换选中图
              const last = el.lastElementChild;
              if (last && last.querySelector && last.querySelector('img')) {
                document.execCommand('insertHTML', false, '<p><br></p>');
                const r2 = document.createRange();
                r2.selectNodeContents(el);
                r2.collapse(false);
                sel.removeAllRanges();
                sel.addRange(r2);
              }
            }"""
        )
        page.wait_for_timeout(150)
    def _insert_html(self, page: Page, html_body: str) -> None:
        if not html_body.strip():
            return
        self._focus_editor_end(page)
        page.evaluate(
            """({ html }) => {
              const el = document.querySelector('.ProseMirror, [contenteditable="true"]');
              if (!el) throw new Error('editor missing');
              el.focus();
              const ok = document.execCommand('insertHTML', false, html);
              if (!ok) {
                el.insertAdjacentHTML('beforeend', html);
                el.dispatchEvent(new InputEvent('input', { bubbles: true }));
              }
            }""",
            {"html": html_body},
        )
        page.wait_for_timeout(300)

    def _editor_image_count(self, page: Page) -> int:
        """统计正文里已有真实 src 的图片（排除空占位）。"""
        try:
            return page.evaluate(
                """() => {
                  const imgs = Array.from(
                    document.querySelectorAll('.ProseMirror img, [contenteditable="true"] img')
                  );
                  return imgs.filter(img => {
                    const src = img.currentSrc || img.src || '';
                    return src && !src.endsWith('#') && src.length > 8;
                  }).length;
                }"""
            )
        except Exception:
            return 0

    def _click_editor_image_button(self, page: Page) -> None:
        for sel in S.EDITOR_IMAGE_BUTTON_SELECTORS:
            loc = page.locator(sel)
            if loc.count() > 0:
                try:
                    loc.first.click(timeout=1500)
                    return
                except Exception:
                    pass
        for text in S.EDITOR_IMAGE_BUTTON_TEXTS:
            loc = page.get_by_role("button", name=re.compile(text))
            if loc.count() > 0:
                loc.first.click()
                return
            loc = page.locator(f"button:has-text('{text}')")
            if loc.count() > 0:
                loc.first.click()
                return
        # 工具栏 icon 兜底：常见带 image 的可点击节点
        clicked = page.evaluate(
            """() => {
              const nodes = Array.from(document.querySelectorAll('button, [role="button"], span, div'));
              for (const el of nodes) {
                const label = (
                  (el.getAttribute('aria-label') || '') +
                  (el.getAttribute('title') || '') +
                  (el.innerText || '')
                ).toLowerCase();
                if (label.includes('图片') || label.includes('image') || label.includes('photo')) {
                  const box = el.getBoundingClientRect();
                  if (box.width > 0 && box.height > 0 && box.top < 220) {
                    el.click();
                    return true;
                  }
                }
              }
              return false;
            }"""
        )
        if not clicked:
            raise RuntimeError("未找到正文「插入图片」按钮，页面可能已改版")

    def _modal_upload_visible(self, page: Page) -> bool:
        """是否有可见的上传弹层（忽略 DOM 里残留的隐藏节点）。"""
        for text in ("本地上传", "上传图片", "支持上传", "免费正版图片"):
            loc = page.locator(f"text={text}")
            n = loc.count()
            for i in range(n):
                try:
                    if loc.nth(i).is_visible():
                        return True
                except Exception:
                    continue
        # 可见 dialog 内的 file input
        dialogs = page.locator("[role='dialog'], .byte-modal, [class*='modal']")
        for i in range(min(dialogs.count(), 5)):
            try:
                d = dialogs.nth(i)
                if d.is_visible() and d.locator("input[type='file']").count() > 0:
                    return True
            except Exception:
                continue
        return False

    def _close_image_modal(self, page: Page) -> None:
        for _ in range(3):
            if not self._modal_upload_visible(page):
                return
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            page.wait_for_timeout(400)
            for sel in (
                "[role='dialog'] button:has-text('取消')",
                ".byte-modal button:has-text('取消')",
                "[role='dialog'] [aria-label='关闭']",
                "[class*='modal'][class*='close']",
            ):
                loc = page.locator(sel)
                if loc.count() > 0:
                    try:
                        if loc.first.is_visible():
                            loc.first.click(timeout=800)
                            page.wait_for_timeout(300)
                            break
                    except Exception:
                        pass

    def _click_text_button(self, page: Page, texts: tuple[str, ...]) -> bool:
        for text in texts:
            loc = page.get_by_role("button", name=re.compile(f"^{re.escape(text)}$"))
            if loc.count() > 0:
                loc.first.click()
                return True
            loc = page.locator(f"button:has-text('{text}')")
            if loc.count() > 0:
                loc.first.click()
                return True
            loc = page.locator(f"text={text}")
            if loc.count() > 0:
                try:
                    loc.first.click(timeout=1500)
                    return True
                except Exception:
                    pass
        return False

    def _set_files_via_chooser_or_input(self, page: Page, files: list[str], click_fn) -> None:
        try:
            with page.expect_file_chooser(timeout=6000) as fc_info:
                click_fn()
            fc_info.value.set_files(files)
            return
        except Exception:
            pass
        # 已有隐藏 file input 时直接赋值，避免二次 click 把弹窗点丢
        inputs = page.locator("input[type='file']")
        if inputs.count() > 0:
            inputs.last.set_input_files(files)
            return
        click_fn()
        page.wait_for_timeout(600)
        inputs = page.locator("input[type='file']")
        if inputs.count() == 0:
            raise RuntimeError("未出现文件选择框")
        inputs.last.set_input_files(files)

    def _wait_image_upload_ui(self, page: Page, timeout_ms: int = 6000) -> bool:
        """等待可见的图片上传弹窗。"""
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            if self._modal_upload_visible(page):
                return True
            page.wait_for_timeout(200)
        return False

    def _ensure_local_upload_ready(self, page: Page) -> None:
        """确保弹窗停在可本地选图的页签。"""
        local = page.locator("text=本地上传")
        has_local = False
        for i in range(local.count()):
            try:
                if local.nth(i).is_visible():
                    has_local = True
                    break
            except Exception:
                pass
        if has_local:
            return
        self._click_text_button(page, S.UPLOAD_IMAGE_TAB_TEXTS)
        page.wait_for_timeout(500)
        tab = page.locator("text=上传图片")
        for i in range(tab.count()):
            try:
                if tab.nth(i).is_visible():
                    tab.nth(i).click(timeout=1500)
                    page.wait_for_timeout(500)
                    break
            except Exception:
                continue

    def _open_body_image_uploader(self, page: Page) -> None:
        """打开正文插图弹窗并切到本地上传。失败会抛错。"""
        self._close_image_modal(page)
        page.wait_for_timeout(200)

        last_err = "未打开图片上传弹窗"
        for attempt in range(3):
            self._focus_editor_end(page)
            # 敲一下方向键/End，进一步取消 NodeSelection
            try:
                page.keyboard.press("End")
                page.keyboard.press("ArrowDown")
            except Exception:
                pass
            page.wait_for_timeout(250)
            self._click_editor_image_button(page)
            if self._wait_image_upload_ui(page, 4500):
                break
            last_err = f"未打开图片上传弹窗(第{attempt + 1}次)"
            self._close_image_modal(page)
            page.wait_for_timeout(300)
        else:
            raise RuntimeError(last_err)

        self._ensure_local_upload_ready(page)
        if not self._modal_upload_visible(page) and page.locator("input[type='file']").count() == 0:
            raise RuntimeError("未找到「本地上传」")

    def _insert_local_image(
        self, page: Page, image_path: Path, caption: str = ""
    ) -> None:
        """插入正文图。caption 仅缓存，由 _fill_body 统一稍后填写，避免选中图片导致下一张弹窗打不开。"""
        if not image_path.is_file():
            raise FileNotFoundError(f"正文插图不存在: {image_path}")

        before = self._editor_image_count(page)

        try:
            self._open_body_image_uploader(page)
        except Exception as e:
            self._shot(page, f"image_insert_fail_{image_path.stem}")
            self._close_image_modal(page)
            raise RuntimeError(f"正文插图打开上传弹窗失败: {image_path.name}: {e}") from e

        def click_local():
            self._ensure_local_upload_ready(page)
            if self._click_text_button(page, S.LOCAL_UPLOAD_TEXTS):
                return
            area = page.locator("text=支持上传")
            for i in range(area.count()):
                try:
                    if area.nth(i).is_visible():
                        area.nth(i).click()
                        return
                except Exception:
                    continue
            if page.locator("input[type='file']").count() > 0:
                return
            raise RuntimeError("未找到「本地上传」")

        try:
            self._set_files_via_chooser_or_input(page, [str(image_path)], click_local)
        except Exception as e:
            self._shot(page, f"image_insert_fail_{image_path.stem}")
            self._close_image_modal(page)
            raise RuntimeError(f"正文插图选择文件失败: {image_path.name}: {e}") from e

        page.wait_for_timeout(1500)
        confirmed = self._click_text_button(page, S.IMAGE_CONFIRM_TEXTS)
        if not confirmed:
            page.wait_for_timeout(800)

        deadline = time.time() + 25
        while time.time() < deadline:
            if self._editor_image_count(page) > before:
                break
            page.wait_for_timeout(400)
        else:
            print(f"警告：插图可能未插入成功: {image_path.name}")
            self._shot(page, f"image_insert_fail_{image_path.stem}")

        self._close_image_modal(page)
        self._focus_editor_end(page)
        page.wait_for_timeout(300)
        # caption 延后填写，见 _fill_body
        _ = caption
        print(f"已插入正文图: {image_path.name}")

    def _fill_image_caption_at(self, page: Page, index: int, caption: str) -> None:
        """把说明写入第 index 张正文图下方的「请输入图片描述」框。"""
        text = clean_image_caption(caption, limit=50)
        if not text:
            return

        clicked = page.evaluate(
            """({ index }) => {
              const imgs = Array.from(
                document.querySelectorAll('.ProseMirror img, [contenteditable="true"] img')
              ).filter(img => {
                const src = img.currentSrc || img.src || '';
                return src && !src.endsWith('#') && src.length > 8;
              });
              if (index < 0 || index >= imgs.length) return false;
              const img = imgs[index];
              img.scrollIntoView({ block: 'center' });
              img.click();
              return true;
            }""",
            {"index": index},
        )
        if not clicked:
            print(f"警告：第 {index + 1} 张图不存在，描述未写入")
            return
        page.wait_for_timeout(450)

        filled = page.evaluate(
            """({ text, index }) => {
              const isCaptionHint = (s) =>
                s.includes('请输入图片描述') ||
                (s.includes('图片描述') && s.includes('最多'));

              const looksEmptyOrPlaceholder = (el) => {
                const t = (el.innerText || el.textContent || el.value || '').trim();
                return !t || isCaptionHint(t);
              };

              const writeTo = (el) => {
                el.scrollIntoView({ block: 'center' });
                el.click();
                el.focus();
                if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {
                  el.value = text;
                  el.dispatchEvent(new Event('input', { bubbles: true }));
                  el.dispatchEvent(new Event('change', { bubbles: true }));
                  return (el.value || '').includes(text.slice(0, Math.min(4, text.length)));
                }
                const current = (el.innerText || '').trim();
                if (isCaptionHint(current) || !current) {
                  el.innerText = '';
                }
                document.execCommand('selectAll', false, null);
                const ok = document.execCommand('insertText', false, text);
                if (!ok || !(el.innerText || '').includes(text.slice(0, Math.min(4, text.length)))) {
                  el.textContent = text;
                }
                el.dispatchEvent(new InputEvent('input', { bubbles: true }));
                return (el.innerText || el.textContent || '').includes(
                  text.slice(0, Math.min(4, text.length))
                );
              };

              const imgs = Array.from(
                document.querySelectorAll('.ProseMirror img, [contenteditable="true"] img')
              ).filter(img => {
                const src = img.currentSrc || img.src || '';
                return src && !src.endsWith('#') && src.length > 8;
              });
              const img = imgs[index];
              if (!img) return false;

              const roots = [];
              let p = img.parentElement;
              for (let i = 0; i < 6 && p; i++, p = p.parentElement) roots.push(p);
              if (img.nextElementSibling) roots.unshift(img.nextElementSibling);

              for (const root of roots) {
                const nodes = [
                  root,
                  ...Array.from(root.querySelectorAll(
                    'input, textarea, [contenteditable="true"], [placeholder], [data-placeholder], div, span, p'
                  )),
                ];
                for (const el of nodes) {
                  if (el.classList && el.classList.contains('ProseMirror')) continue;
                  const ph = (
                    (el.getAttribute('placeholder') || '') +
                    (el.getAttribute('data-placeholder') || '') +
                    (el.getAttribute('aria-placeholder') || '') +
                    (el.innerText || '') +
                    (el.textContent || '')
                  );
                  if (!isCaptionHint(ph)) continue;
                  const box = el.getBoundingClientRect();
                  if (box.width < 20 || box.height < 8) continue;
                  if (!looksEmptyOrPlaceholder(el) &&
                      !(el.innerText || '').includes('请输入图片描述')) continue;
                  if (writeTo(el)) return true;
                }
              }
              return false;
            }""",
            {"text": text, "index": index},
        )

        if not filled:
            try:
                loc = page.get_by_placeholder(re.compile(r"图片描述"))
                if loc.count() > index:
                    target = loc.nth(index)
                    target.scroll_into_view_if_needed(timeout=2000)
                    target.click(timeout=2000)
                    target.fill(text)
                    filled = True
            except Exception:
                filled = False

        if filled:
            page.wait_for_timeout(250)
            print(f"已填写图片描述[{index + 1}]: {text}")
        else:
            print(f"警告：第 {index + 1} 张图描述框未写入: {text}")
            self._shot(page, f"caption_fill_fail_{index + 1}")
        # 取消选中，避免影响后续操作
        self._focus_editor_end(page)

    def _fill_body(self, page: Page, payload: ArticlePayload) -> None:
        base_dir = payload.article_dir
        if base_dir is None and payload.cover_images:
            # 兜底：封面所在目录
            base_dir = payload.cover_images[0].parent

        blocks = split_content_blocks(payload.content, payload.content_format, base_dir)
        editor = self._get_editor(page)
        editor.click()
        page.wait_for_timeout(400)
        self._clear_editor(page)
        page.wait_for_timeout(200)

        image_count = 0
        pending_captions: list[str] = []
        for block in blocks:
            if block.kind == "html":
                self._insert_html(page, str(block.value))
            else:
                # 先插完全部图，再统一填描述，避免选中图片后工具栏弹窗打不开
                self._insert_local_image(page, Path(block.value), caption="")
                pending_captions.append(block.alt or "")
                image_count += 1

        page.wait_for_timeout(400)
        for idx, cap in enumerate(pending_captions):
            if not cap:
                continue
            self._fill_image_caption_at(page, idx, cap)

        page.wait_for_timeout(500)
        self._shot(page, "body_filled")
        print(f"正文已填入：{len(blocks)} 个块，其中本地插图 {image_count} 张")
    def _upload_covers(self, page: Page, images: list[Path], three: bool = False) -> None:
        existing = [p for p in images if p.exists()]
        if not existing:
            raise FileNotFoundError(f"封面文件不存在: {images}")

        self._close_image_modal(page)
        page.wait_for_timeout(400)
        limit = 3 if three else 1
        files = [str(p) for p in existing[:limit]]

        # 确保封面模式正确
        self._click_label(page, "三图" if three else "单图")
        page.wait_for_timeout(400)

        def open_cover_uploader():
            opened = False
            # 1) 点封面「+」槽（div.article-cover-add）
            add_slot = page.locator(S.COVER_ADD_SELECTOR)
            if add_slot.count() > 0:
                add_slot.first.click(timeout=3000)
                page.wait_for_timeout(800)
                opened = True
            else:
                # 2) 已有图时点「替换」
                for text in ("替换", "编辑"):
                    region = page.locator("text=展示封面").locator("xpath=ancestor::div[2]")
                    loc = region.locator(f"text={text}")
                    if loc.count() > 0:
                        try:
                            loc.first.click(timeout=2000)
                            page.wait_for_timeout(800)
                            opened = True
                            break
                        except Exception:
                            pass
            if not opened:
                raise RuntimeError("未找到封面上传入口（article-cover-add / 替换）")

            # 弹窗默认在「正文图片」，必须先切到「上传图片」
            if not self._click_text_button(page, S.UPLOAD_IMAGE_TAB_TEXTS):
                tab = page.locator("text=上传图片")
                if tab.count() > 0:
                    tab.first.click()
                else:
                    raise RuntimeError("未找到弹窗页签「上传图片」")
            page.wait_for_timeout(500)

            # 再点「本地上传」触发选文件
            if not self._click_text_button(page, S.LOCAL_UPLOAD_TEXTS):
                raise RuntimeError("未点到封面「本地上传」")

        try:
            self._set_files_via_chooser_or_input(page, files, open_cover_uploader)
        except Exception as e:
            self._shot(page, "cover_upload_fail")
            raise RuntimeError(f"封面上传失败: {e}") from e

        page.wait_for_timeout(2000)
        self._click_text_button(page, S.IMAGE_CONFIRM_TEXTS)
        self._close_image_modal(page)
        page.wait_for_timeout(500)
        print(f"已上传封面 {len(files)} 张")

    def _open_publish_settings(self, page: Page) -> None:
        for text in S.PUBLISH_SETTINGS:
            loc = page.locator(f"text={text}")
            if loc.count() > 0:
                try:
                    loc.first.click(timeout=1500)
                    page.wait_for_timeout(600)
                except PlaywrightTimeoutError:
                    pass
                return

    def _apply_declarations(self, page: Page, decls: Declarations) -> None:
        self._shot(page, "before_declarations")

        if decls.cover_mode is not None:
            self._click_label(page, decls.cover_mode.value)

        if decls.ad is True:
            self._click_label(page, S.AD_ON[0])
        elif decls.ad is False:
            self._click_label(page, S.AD_OFF[0])

        if decls.toutiao_first is not None:
            self._set_checkbox_by_labels(page, S.CLAIM_FIRST_LABELS, checked=decls.toutiao_first)

        if decls.sync_weitoutiao is not None:
            self._set_sync_weitoutiao(page, checked=decls.sync_weitoutiao)

        if decls.work_claims:
            self._apply_work_claims(page, decls.work_claims)

        self._shot(page, "after_declarations")

    def _apply_work_claims(self, page: Page, claims: list[str]) -> None:
        """勾选「作品声明」：只在该区域内操作，点真实 checkbox 并校验。"""
        try:
            header = page.locator("text=作品声明").first
            header.scroll_into_view_if_needed(timeout=3000)
            page.wait_for_timeout(500)
        except Exception:
            print("警告：未滚动到「作品声明」区域")

        for label in claims:
            want = re.sub(r"\s+", "", label)
            result = page.evaluate(
                """({ want }) => {
                  const headers = Array.from(document.querySelectorAll('*')).filter(el => {
                    const t = (el.innerText || '').trim();
                    return t === '作品声明' || (t.startsWith('作品声明') && t.length < 20);
                  });
                  let root = null;
                  for (const h of headers) {
                    let cur = h.parentElement;
                    for (let i = 0; i < 8 && cur; i++, cur = cur.parentElement) {
                      const txt = cur.innerText || '';
                      if (txt.includes('取材网络') || txt.includes('引用AI') ||
                          txt.includes('个人观点')) {
                        root = cur;
                        break;
                      }
                    }
                    if (root) break;
                  }
                  if (!root) root = document.body;

                  const normalize = (s) => (s || '').replace(/\\s+/g, '').replace(/,/g, '，');
                  const wantN = normalize(want);

                  const isChecked = (box) => {
                    if (!box) return false;
                    const aria = box.getAttribute && box.getAttribute('aria-checked');
                    if (aria === 'true') return true;
                    if (aria === 'false') return false;
                    if (box.checked === true) return true;
                    const cls = (box.className || '').toString();
                    if (cls.includes('checked') || cls.includes('is-checked') ||
                        cls.includes('selected')) return true;
                    const inp = box.matches && box.matches('input[type="checkbox"]')
                      ? box
                      : box.querySelector && box.querySelector('input[type="checkbox"]');
                    return !!(inp && inp.checked);
                  };

                  const nodes = Array.from(root.querySelectorAll(
                    'label, [role="checkbox"], span, div, p, li'
                  ));
                  let target = null;
                  for (const el of nodes) {
                    const own = Array.from(el.childNodes)
                      .filter(n => n.nodeType === Node.TEXT_NODE)
                      .map(n => (n.textContent || '').trim())
                      .join('');
                    const raw = normalize(own || '');
                    const full = normalize(el.innerText || '');
                    const hit = (raw && raw === wantN) || full === wantN;
                    if (!hit) continue;
                    if ((el.innerText || '').length > want.length + 24) continue;
                    target = el;
                    break;
                  }
                  if (!target) {
                    for (const el of nodes) {
                      if (normalize(el.innerText || '') === wantN) {
                        target = el;
                        break;
                      }
                    }
                  }
                  if (!target) return { ok: false, reason: 'not_found' };

                  const box =
                    target.closest('[role="checkbox"]') ||
                    target.querySelector('[role="checkbox"]') ||
                    target.closest('label') ||
                    target.querySelector('input[type="checkbox"]') ||
                    target;
                  const clickable = box.closest('label') || box;
                  clickable.scrollIntoView({ block: 'center' });
                  if (!isChecked(box)) {
                    clickable.click();
                    const inp = clickable.querySelector &&
                      clickable.querySelector('input[type="checkbox"]');
                    if (inp && !inp.checked) inp.click();
                  }
                  return { ok: isChecked(box) || isChecked(clickable), reason: 'clicked' };
                }""",
                {"want": want},
            )

            if result and result.get("ok"):
                page.wait_for_timeout(400)
                print(f"已勾选作品声明: {label}")
                continue

            try:
                section = page.locator("text=作品声明").first.locator(
                    "xpath=ancestor::div[contains(., '个人观点') or contains(., '取材网络')][1]"
                )
                loc = section.get_by_text(label, exact=True)
                if loc.count() == 0:
                    loc = page.get_by_text(label, exact=True)
                if loc.count() > 0:
                    loc.last.scroll_into_view_if_needed(timeout=2000)
                    loc.last.click(timeout=2000)
                    page.wait_for_timeout(400)
                    print(f"已勾选作品声明(二次): {label}")
                    continue
            except Exception:
                pass

            print(f"警告：未找到或未勾上作品声明选项: {label}")
            self._shot(page, "work_claim_fail")

    def _click_label(self, page: Page, label: str, role_hint: str = "") -> bool:
        # 精确文本优先
        loc = page.get_by_text(label, exact=True)
        if loc.count() > 0:
            loc.first.click()
            page.wait_for_timeout(400)
            return True
        loc = page.locator(f"text={label}")
        if loc.count() > 0:
            loc.first.click()
            page.wait_for_timeout(400)
            return True
        # JS 兜底
        clicked = page.evaluate(
            """({ label }) => {
              const nodes = Array.from(document.querySelectorAll('*'));
              for (const el of nodes) {
                const t = (el.innerText || el.textContent || '').trim();
                if (t === label || t.includes(label)) {
                  const clickable = el.closest('[role="radio"], [role="checkbox"], label, button') || el;
                  clickable.click();
                  return true;
                }
              }
              return false;
            }""",
            {"label": label},
        )
        page.wait_for_timeout(400)
        return bool(clicked)

    def _set_sync_weitoutiao(self, page: Page, checked: bool) -> None:
        """开关「同时发布微头条」。页面默认常为勾选，取消同步必须点掉。"""
        ok = page.evaluate(
            """({ checked }) => {
              const norm = (s) => (s || '').replace(/\\s+/g, '');
              const isOn = (box) => {
                if (!box) return false;
                const aria = box.getAttribute && box.getAttribute('aria-checked');
                if (aria === 'true') return true;
                if (aria === 'false') return false;
                if (box.checked === true) return true;
                const cls = (box.className || '').toString();
                if (cls.includes('checked') || cls.includes('is-checked')) return true;
                const inp = box.matches && box.matches('input[type="checkbox"]')
                  ? box
                  : box.querySelector && box.querySelector('input[type="checkbox"]');
                return !!(inp && inp.checked);
              };
              // 优先找文案里带「微头条」且不太长的行
              const nodes = Array.from(document.querySelectorAll(
                'label, [role="checkbox"], span, div, p, li'
              ));
              let target = null;
              for (const el of nodes) {
                const t = norm(el.innerText || '');
                if (!t.includes('微头条')) continue;
                if (t.length > 40) continue;  // 排除大容器
                // 「作品声明」等无关区域排除
                if (t.includes('作品声明') || t.includes('取材网络')) continue;
                target = el;
                // 更偏好含「同时发布」的
                if (t.includes('同时发布') || t.includes('发布至')) break;
              }
              if (!target) return false;
              const box =
                target.closest('[role="checkbox"]') ||
                target.querySelector('[role="checkbox"]') ||
                target.closest('label') ||
                target.querySelector('input[type="checkbox"]') ||
                target;
              const clickable = box.closest('label') || box;
              clickable.scrollIntoView({ block: 'center' });
              if (isOn(box) !== checked) {
                clickable.click();
                const inp = clickable.querySelector &&
                  clickable.querySelector('input[type="checkbox"]');
                if (inp && inp.checked !== checked) inp.click();
              }
              return isOn(box) === checked || isOn(clickable) === checked;
            }""",
            {"checked": checked},
        )
        if ok:
            page.wait_for_timeout(400)
            print(f"已{'勾选' if checked else '取消'}同步发布微头条")
            return
        # 文案兜底
        self._set_checkbox_by_labels(page, S.SYNC_WEITOUTIAO, checked=checked)

    def _set_checkbox_by_labels(self, page: Page, labels: tuple[str, ...], checked: bool) -> None:
        for label in labels:
            found = page.evaluate(
                """({ label, checked }) => {
                  const want = label.replace(/\\s+/g, '');
                  const all = Array.from(document.querySelectorAll(
                    '[role="checkbox"], label, .checkbox, span, div'
                  ));
                  for (const el of all) {
                    const raw = (el.innerText || el.textContent || '').trim();
                    if (!raw) continue;
                    const t = raw.replace(/\\s+/g, '');
                    if (!t.includes(want)) continue;
                    if (t.length > want.length + 30) continue;
                    const box = el.closest('[role="checkbox"]') || el.querySelector('[role="checkbox"]') || el;
                    const aria = box.getAttribute && box.getAttribute('aria-checked');
                    const isOn = aria === 'true' || box.checked === true ||
                      (box.className || '').includes('checked');
                    if (checked !== isOn) {
                      (box.closest('label') || box).click();
                    }
                    return true;
                  }
                  return false;
                }""",
                {"label": label, "checked": checked},
            )
            if found:
                page.wait_for_timeout(400)
                return
        # 找不到就跳过（不强制失败），由调用方根据截图排查
        print(f"警告：未找到声明选项 {labels}，已跳过（checked={checked}）")
    def _click_by_texts(self, page: Page, texts: tuple[str, ...], required: bool = False) -> bool:
        for text in texts:
            btn = page.get_by_role("button", name=re.compile(re.escape(text)))
            if btn.count() > 0:
                btn.first.click()
                return True
            loc = page.locator(f"button:has-text('{text}')")
            if loc.count() > 0:
                loc.first.click()
                return True
            loc = page.locator(f"text={text}")
            if loc.count() > 0:
                loc.first.click()
                return True
        if required:
            raise RuntimeError(f"未找到按钮：{texts}")
        return False
