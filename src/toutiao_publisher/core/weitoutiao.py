from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import Page

from toutiao_publisher.core import selectors as S
from toutiao_publisher.core.browser import chrome_context
from toutiao_publisher.core.long_publish import format_bind_comment
from toutiao_publisher.core.paths import default_debug_dir, default_profile_dir
from toutiao_publisher.core.publisher import ToutiaoPublisher
from toutiao_publisher.models import PublishMode


class WeitoutiaoPublisher:
    """独立发布微头条，并可选在评论区绑定长文链接。"""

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
        path = self.debug_dir / f"{int(time.time())}_wtt_{name}.png"
        try:
            page.screenshot(path=str(path), full_page=True)
        except Exception:
            pass

    def submit(
        self,
        *,
        body: str,
        images: list[Path] | None = None,
        mode: PublishMode = PublishMode.DRAFT,
        bind_url: str = "",
        bind_title: str = "",
        bind_in_comment: bool = True,
        keep_browser_open: bool = False,
    ) -> dict:
        images = [p for p in (images or []) if Path(p).is_file()]
        text = (body or "").strip()
        if not text:
            raise ValueError("微头条正文为空")

        with chrome_context(self.profile_dir, headless=self.headless) as (_, _, page):
            auth = ToutiaoPublisher(
                profile_dir=self.profile_dir, headless=False, debug=self.debug
            )
            logged_in, _ = auth.ensure_login_on_page(page, timeout_sec=300)
            if not logged_in:
                self._shot(page, "not_logged_in")
                raise RuntimeError("登录失败或超时，无法继续发布。请重试或手动运行：toutiao login")

            page.goto(S.WEITOUTIAO_PUBLISH_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(3000)
            self._shot(page, "publish_page")
            if self._is_login_wall(page):
                logged_in, _ = auth.ensure_login_on_page(page, timeout_sec=300)
                if not logged_in or self._is_login_wall(page):
                    raise RuntimeError("打开微头条发布页时仍未登录，请重试")
                page.goto(S.WEITOUTIAO_PUBLISH_URL, wait_until="domcontentloaded")
                page.wait_for_timeout(3000)

            self._fill_body(page, text)
            if images:
                self._upload_images(page, images)
            self._shot(page, "filled")

            if mode == PublishMode.DRAFT:
                # 微头条页多数无独立存草稿；尽量点「存草稿」，否则仅保留填写结果
                clicked = self._click_texts(page, ("存草稿", "保存草稿"), required=False)
                page.wait_for_timeout(2000)
                result = {
                    "ok": True,
                    "mode": "draft",
                    "message": "已填写微头条（草稿）" + ("，已点存草稿" if clicked else "，请在页面确认"),
                    "bind_url": bind_url or None,
                }
            else:
                self._click_texts(page, ("发布",), required=True)
                page.wait_for_timeout(3000)
                self._shot(page, "published")
                comment_ok = False
                comment_msg = ""
                if bind_url and bind_in_comment:
                    wait_s = S.POST_PUBLISH_WAIT_MS / 1000
                    print(f"微头条已提交，等待审核/可评论 {wait_s:.0f} 秒后再绑定长文…")
                    page.wait_for_timeout(S.POST_PUBLISH_WAIT_MS)
                    comment_ok, comment_msg = self._bind_long_in_comment(
                        page, bind_url=bind_url, bind_title=bind_title
                    )
                result = {
                    "ok": True,
                    "mode": "publish",
                    "url": page.url,
                    "bind_url": bind_url or None,
                    "bind_comment_ok": comment_ok if bind_url else None,
                    "message": (
                        "微头条已发布"
                        + (
                            f"；评论区绑定长文：{'成功' if comment_ok else '失败 — ' + comment_msg}"
                            if bind_url
                            else ""
                        )
                    ),
                }

            if keep_browser_open:
                try:
                    input("浏览器保持打开，确认无误后按回车关闭…")
                except EOFError:
                    page.wait_for_timeout(8000)
            return result

    def _is_login_wall(self, page: Page) -> bool:
        url = page.url.lower()
        if any(h in url for h in S.LOGIN_HINTS):
            return True
        try:
            body = page.locator("body").inner_text(timeout=2000)
        except Exception:
            body = ""
        return any(x in body for x in ("扫码登录", "手机号登录", "验证码登录"))

    def _fill_body(self, page: Page, text: str) -> None:
        # 优先 contenteditable / textarea
        filled = page.evaluate(
            """({ text }) => {
              const cands = [
                ...document.querySelectorAll('[contenteditable="true"]'),
                ...document.querySelectorAll('textarea'),
              ];
              for (const el of cands) {
                const box = el.getBoundingClientRect();
                if (box.width < 80 || box.height < 40) continue;
                el.focus();
                el.click();
                if (el.tagName === 'TEXTAREA') {
                  el.value = text;
                  el.dispatchEvent(new Event('input', { bubbles: true }));
                  return true;
                }
                el.innerText = '';
                document.execCommand('selectAll', false, null);
                document.execCommand('insertText', false, text);
                if (!(el.innerText || '').includes(text.slice(0, 6))) {
                  el.innerText = text;
                }
                el.dispatchEvent(new InputEvent('input', { bubbles: true }));
                return true;
              }
              return false;
            }""",
            {"text": text},
        )
        if not filled:
            loc = page.locator("[contenteditable='true'], textarea")
            if loc.count() == 0:
                raise RuntimeError("未找到微头条编辑框")
            loc.first.click()
            tag = (loc.first.evaluate("e => e.tagName") or "").lower()
            if tag == "textarea":
                loc.first.fill(text)
            else:
                page.keyboard.type(text, delay=5)
        page.wait_for_timeout(500)

    def _upload_images(self, page: Page, images: list[Path]) -> None:
        files = [str(p) for p in images[:9]]
        # 直接找 file input
        inputs = page.locator("input[type='file']")
        if inputs.count() > 0:
            try:
                inputs.last.set_input_files(files)
                page.wait_for_timeout(2000)
                self._click_texts(page, ("确定", "完成", "插入"), required=False)
                print(f"已上传微头条配图 {len(files)} 张")
                return
            except Exception:
                pass

        # 点「图片」再选本地上传
        opened = False
        for text in ("图片", "添加图片", "上传图片"):
            loc = page.get_by_role("button", name=re.compile(text))
            if loc.count() > 0:
                loc.first.click()
                opened = True
                break
            loc = page.locator(f"text={text}")
            if loc.count() > 0:
                try:
                    loc.first.click(timeout=1500)
                    opened = True
                    break
                except Exception:
                    pass
        page.wait_for_timeout(800)
        if not opened and page.locator("input[type='file']").count() == 0:
            print("警告：未找到微头条配图入口，跳过配图")
            self._shot(page, "image_entry_fail")
            return

        # 切到本地上传
        for t in ("本地上传", "上传图片"):
            loc = page.locator(f"text={t}")
            for i in range(loc.count()):
                try:
                    if loc.nth(i).is_visible():
                        loc.nth(i).click(timeout=1500)
                        page.wait_for_timeout(400)
                        break
                except Exception:
                    continue

        try:
            with page.expect_file_chooser(timeout=5000) as fc:
                # 再点一次本地上传或上传区
                clicked = False
                for t in ("本地上传", "支持上传", "点击上传"):
                    loc = page.locator(f"text={t}")
                    if loc.count() > 0:
                        loc.first.click()
                        clicked = True
                        break
                if not clicked:
                    raise RuntimeError("no chooser trigger")
            fc.value.set_files(files)
        except Exception:
            inputs = page.locator("input[type='file']")
            if inputs.count() == 0:
                print("警告：微头条配图上传失败")
                self._shot(page, "image_upload_fail")
                return
            inputs.last.set_input_files(files)

        page.wait_for_timeout(2000)
        self._click_texts(page, ("确定", "完成", "插入"), required=False)
        page.wait_for_timeout(800)
        print(f"已上传微头条配图 {len(files)} 张")

    def bind_long_article_comment(
        self,
        *,
        bind_url: str,
        bind_title: str = "",
        keep_browser_open: bool = False,
    ) -> dict:
        """单独补绑：打开最新微头条并在评论区写入长文链接（审核通过后更稳）。"""
        with chrome_context(self.profile_dir, headless=self.headless) as (_, _, page):
            auth = ToutiaoPublisher(
                profile_dir=self.profile_dir, headless=False, debug=self.debug
            )
            logged_in, _ = auth.ensure_login_on_page(page, timeout_sec=300)
            if not logged_in:
                raise RuntimeError("登录失败或超时，无法绑定评论。请重试或手动运行：toutiao login")
            ok, msg = self._bind_long_in_comment(
                page, bind_url=bind_url, bind_title=bind_title
            )
            if keep_browser_open:
                try:
                    input("浏览器保持打开，确认无误后按回车关闭…")
                except EOFError:
                    page.wait_for_timeout(5000)
            return {"ok": ok, "message": msg, "bind_url": bind_url}

    def _bind_long_in_comment(
        self, page: Page, *, bind_url: str, bind_title: str
    ) -> tuple[bool, str]:
        """在最新微头条评论区写长文链接（审核中时可能无法评论）。"""
        comment = format_bind_comment(bind_url, bind_title)
        try:
            page.goto(S.WEITOUTIAO_MANAGE_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(3000)
            # 确保在微头条页签
            for tab in ("微头条",):
                loc = page.locator(f"text={tab}")
                for i in range(min(loc.count(), 5)):
                    try:
                        if loc.nth(i).is_visible():
                            loc.nth(i).click(timeout=1200)
                            page.wait_for_timeout(800)
                            break
                    except Exception:
                        continue

            self._shot(page, "before_comment")
            body = ""
            try:
                body = page.locator("body").inner_text(timeout=2000)
            except Exception:
                pass
            if "审核中" in body and "已发布" not in body.split("审核中")[0][-80:]:
                # 列表里最新条仍在审核：先不硬点隐藏输入框
                print("提示：最新微头条仍在审核中，评论区绑定将尝试打开前台页；失败请审核通过后执行 toutiao wtt bind")

            # 优先找「分享/复制链接/打开」拿到前台 URL，再到 www.toutiao.com 评论
            public_url = page.evaluate(
                """() => {
                  const anchors = Array.from(document.querySelectorAll('a[href]'));
                  for (const a of anchors) {
                    const h = a.href || '';
                    if (/toutiao\\.com\\/(w\\/|i\\d+|item\\/)/.test(h) && !/mp\\.toutiao/.test(h)) {
                      return h;
                    }
                  }
                  return null;
                }"""
            )
            if public_url:
                page.goto(str(public_url), wait_until="domcontentloaded")
                page.wait_for_timeout(3500)
            else:
                # 点第一条微头条正文区域进入详情（避免点到「修改」）
                opened = page.evaluate(
                    """() => {
                      const nodes = Array.from(document.querySelectorAll('div, p, a, span'));
                      for (const el of nodes) {
                        const t = (el.innerText || '').trim();
                        if (t.length < 30 || t.length > 400) continue;
                        if (t.includes('审核') || t.includes('修改') || t.includes('更多')) continue;
                        // 微头条开头特征
                        if (t.includes('操场') || t.includes('体育') || t.includes('下雨')) {
                          el.click();
                          return true;
                        }
                      }
                      return false;
                    }"""
                )
                page.wait_for_timeout(2500)
                if not opened and not public_url:
                    return False, "未打开微头条详情（可能仍在审核中）"

            # 只点可见的评论框
            filled = page.evaluate(
                """({ comment }) => {
                  const isVisible = (el) => {
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    return r.width > 40 && r.height > 16 &&
                      st.visibility !== 'hidden' && st.display !== 'none' &&
                      r.bottom > 0 && r.top < window.innerHeight;
                  };
                  const cands = [
                    ...document.querySelectorAll('textarea'),
                    ...document.querySelectorAll('[contenteditable="true"]'),
                    ...document.querySelectorAll('[placeholder*="评论"], [placeholder*="说点什么"]'),
                  ];
                  for (const el of cands) {
                    if (!isVisible(el)) continue;
                    const ph = el.getAttribute('placeholder') || '';
                    // 跳过后台「回复评论」管理框
                    if (ph.includes('积极回复') || ph.includes('吸引更多人评论')) continue;
                    el.scrollIntoView({ block: 'center' });
                    el.click();
                    el.focus();
                    if (el.tagName === 'TEXTAREA') {
                      el.value = comment;
                      el.dispatchEvent(new Event('input', { bubbles: true }));
                    } else {
                      el.innerText = '';
                      document.execCommand('insertText', false, comment);
                      if (!(el.innerText || '').includes(comment.slice(0, 4))) {
                        el.textContent = comment;
                      }
                      el.dispatchEvent(new InputEvent('input', { bubbles: true }));
                    }
                    return true;
                  }
                  return false;
                }""",
                {"comment": comment},
            )
            if not filled:
                self._shot(page, "comment_fail")
                return False, "未找到可见评论框（审核中或页面无评论入口）；请通过后运行 toutiao wtt bind"

            page.wait_for_timeout(400)
            sent = self._click_texts(page, ("发布", "发送"), required=False)
            page.wait_for_timeout(1200)
            self._click_texts(page, ("置顶", "设为置顶"), required=False)
            page.wait_for_timeout(600)
            self._shot(page, "after_comment")
            return True, "已尝试在评论区绑定长文" if sent or filled else "评论可能未发出"
        except Exception as e:
            self._shot(page, "comment_fail")
            return False, str(e)
    def _click_texts(self, page: Page, texts: tuple[str, ...], required: bool = False) -> bool:
        for text in texts:
            btn = page.get_by_role("button", name=re.compile(f"^{re.escape(text)}$"))
            if btn.count() > 0:
                btn.first.click()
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
        if required:
            raise RuntimeError(f"未找到按钮：{texts}")
        return False
