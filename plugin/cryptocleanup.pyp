# -*- coding: utf-8 -*-
"""
Cinema 4D 扩展：渲染后删除文件夹

安装：把整个 cryptocleanup 文件夹放进下面两个目录之一，然后重启 C4D
  用户目录  %APPDATA%\\Maxon\\Maxon Cinema 4D 2024_XXXX\\plugins
  安装目录  <C4D 安装路径>\\plugins

菜单：扩展 -> 渲染后删除文件夹
日志：cryptocleanup.log（与本文件同目录）

组成
  SettingsCommand / SettingsDialog : 扩展菜单里的设置界面（写 JSON 配置）
  CleanupRunner (MessageData)      : 后台守护，渲染结束后按配置执行
触发双通道
  A) EVMSG_RAYTRACER_FINISHED（快，SDK 私有事件，不保证必发）
  B) 1 秒心跳轮询 CHECKISRUNNING_EXTERNALRENDERING，检测 True->False 落沿
"""

import os
import sys
import time

import c4d

CMD_PLUGIN_ID = 1057722
MSG_PLUGIN_ID = 1057721
PLUGIN_TITLE = "渲染后删除文件夹"
PLUGIN_VERSION = "2026-11-27.4"

try:
    _HERE = os.path.dirname(os.path.abspath(__file__))
except NameError:
    _HERE = c4d.storage.GeGetStartupPath()

if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import cryptocleanup_core as core  # noqa: E402

CONFIG_PATH = os.path.join(_HERE, "cryptocleanup.json")
LOG_PATH = os.path.join(_HERE, "cryptocleanup.log")

_LOG = core.make_logger(LOG_PATH)
_EVMSG_DONE = getattr(c4d, "EVMSG_RAYTRACER_FINISHED", None)

# 渲染队列元素状态（部分版本未必全部导出，取不到就跳过对应判断）
_RM_DONE_STATES = {getattr(c4d, name, None) for name in
                   ("RM_FINISHED", "RM_STOPPED", "RM_ERROR", "RM_ERROR2")}
_RM_DONE_STATES.discard(None)


def raw_output_path():
    """渲染设置里的原始输出路径（可能带未解析的 $token）。"""
    doc = c4d.documents.GetActiveDocument()
    if doc is None:
        return None
    rdata = doc.GetActiveRenderData()
    if rdata is None:
        return None
    raw = rdata[c4d.RDATA_PATH] or ""
    if not raw:
        return None
    raw = str(raw).replace("\\", "/")
    if not os.path.isabs(raw):
        base = doc.GetDocumentPath() or ""
        if not base:
            return None
        raw = os.path.join(base, raw)
    return raw


def render_output_dir():
    raw = raw_output_path()
    if not raw:
        return None
    return core.nearest_existing_root(raw)


def all_output_roots():
    """
    收集所有打开文档的渲染输出根目录。
    渲染队列里的批量任务未必是「当前活动文档」，只看 ActiveDocument 会漏。
    """
    roots = []
    doc = c4d.documents.GetFirstDocument()
    while doc is not None:
        try:
            rdata = doc.GetActiveRenderData()
            if rdata is not None:
                raw = str(rdata[c4d.RDATA_PATH] or "").replace("\\", "/")
                if raw:
                    doc_path = doc.GetDocumentPath() or ""
                    if not os.path.isabs(raw):
                        # 相对路径 + 文档没保存（批量渲染时活动文档是临时副本）→ 无法定位，直接跳过
                        if not doc_path:
                            doc = doc.GetNext()
                            continue
                        raw = os.path.join(doc_path, raw)
                    root = core.nearest_existing_root(raw)
                    if root and not core.is_drive_root(root):
                        roots.append(root)
        except Exception:
            pass
        doc = doc.GetNext()

    uniq = []
    seen = set()
    for r in roots:
        key = os.path.normcase(os.path.abspath(r))
        if key not in seen:
            seen.add(key)
            uniq.append(r)

    # 渲染队列：直接用队列里登记的 .c4d 路径推输出目录。
    # 批量渲染时活动文档是未保存的临时副本，靠文档取路径会失败，这条才是可靠来源。
    try:
        batch = c4d.documents.GetBatchRender()
        if batch is not None:
            for i in range(batch.GetElementCount()):
                try:
                    scene = batch.GetElement(i)
                except Exception:
                    continue
                if not scene:
                    continue
                folder = os.path.dirname(os.path.normpath(str(scene).replace("\\", "/")))
                if folder and not core.is_drive_root(folder):
                    key = os.path.normcase(os.path.abspath(folder))
                    if key not in seen:
                        seen.add(key)
                        uniq.append(folder)
    except Exception:
        pass

    return uniq


# ---------------------------------------------------------------- 设置界面

ID_ENABLED = 1001
ID_NAMES = 1002
ID_DELAY = 1003
ID_CLEAN_NOW = 1004
ID_DIAG = 1005
ID_GROUP_MAIN = 1100
ID_GROUP_DELAY = 1101
ID_GROUP_ACTIONS = 1102
ID_LBL_NAMES = 1200
ID_LBL_WAIT = 1201
ID_LBL_SEC = 1202


def diagnose(log):
    """把当前状态写进日志，用于定位「为什么不删」。"""
    log("===== 诊断报告 =====")
    log("C4D=%s  Python=%s" % (c4d.GetC4DVersion(), sys.version.split()[0]))

    try:
        batch = c4d.documents.GetBatchRender()
        if batch is not None:
            log("BatchRender: IsRendering=%s 任务数=%s" % (batch.IsRendering(), batch.GetElementCount()))
            for i in range(batch.GetElementCount()):
                try:
                    log("  任务[%d] 状态=%s 文件=%s"
                        % (i, batch.GetElementStatus(i), batch.GetElement(i)))
                except Exception as exc:
                    log("  任务[%d] 读取失败: %r" % (i, exc))
        else:
            log("BatchRender: 取不到对象")
    except Exception as exc:
        log("BatchRender 读取失败: %r" % exc)

    try:
        log("CheckIsRunning(EXTERNALRENDERING)=%s"
            % bool(c4d.CheckIsRunning(c4d.CHECKISRUNNING_EXTERNALRENDERING)))
    except Exception as exc:
        log("CheckIsRunning 失败: %r" % exc)

    doc = c4d.documents.GetActiveDocument()
    if doc is not None:
        rdata = doc.GetActiveRenderData()
        log("活动文档=%s" % (doc.GetDocumentPath() or "(未保存)"))
        log("RDATA_PATH=%s" % (rdata[c4d.RDATA_PATH] if rdata is not None else "(无渲染设置)"))

    roots = all_output_roots()
    log("解析出的根目录=%r" % (roots,))
    if not roots:
        log("!! 根目录为空，扫描根本不会执行 —— 问题就在这里")

    cfg, _err = core.load_config(CONFIG_PATH)
    names = {str(n).strip().lower() for n in (cfg.get("names") or [])}
    for root in roots:
        if not os.path.isdir(root):
            log("  [%s] 目录不存在" % root)
            continue
        try:
            entries = sorted(os.listdir(root))
        except Exception as exc:
            log("  [%s] 读取失败: %r" % (root, exc))
            continue
        hits = [e for e in entries if e.lower() in names and os.path.isdir(os.path.join(root, e))]
        log("  [%s] 子项=%d 命中=%r" % (root, len(entries), hits))
        for h in hits:
            p = os.path.join(root, h)
            mt = core.newest_mtime(p)
            log("     %s 最新文件=%s 回收站可用=%s"
                % (h, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mt)) if mt else "空目录",
                   core.has_recycle_bin(p)))
    log("===== 诊断结束 =====")


class SettingsDialog(c4d.gui.GeDialog):

    def CreateLayout(self):
        self.SetTitle(PLUGIN_TITLE)

        self.GroupBegin(ID_GROUP_MAIN, c4d.BFH_SCALEFIT | c4d.BFV_SCALEFIT, 1, 0, "")
        self.GroupSpace(4, 8)

        self.AddCheckbox(ID_ENABLED, c4d.BFH_LEFT, 0, 0, "启用（渲染结束后自动删除）")

        self.AddStaticText(ID_LBL_NAMES, c4d.BFH_LEFT, 0, 0,
                           "要删除的文件夹名（每行一个，加一行就是新增）：", 0)
        # 注意：Python 版顺序是 (initw, inith)，跟 C++ SDK 相反
        self.AddMultiLineEditText(ID_NAMES, c4d.BFH_SCALEFIT | c4d.BFV_SCALEFIT,
                                  initw=0, inith=120, style=0)

        self.GroupBegin(ID_GROUP_DELAY, c4d.BFH_LEFT, 3, 1, "")
        self.AddStaticText(ID_LBL_WAIT, c4d.BFH_LEFT, 0, 0, "渲染结束后等待", 0)
        self.AddEditText(ID_DELAY, c4d.BFH_LEFT, 60, 0)
        self.AddStaticText(ID_LBL_SEC, c4d.BFH_LEFT, 0, 0, "秒再删除", 0)
        self.GroupEnd()

        self.GroupEnd()

        self.GroupBegin(ID_GROUP_ACTIONS, c4d.BFH_LEFT, 2, 1, "")
        self.AddButton(ID_CLEAN_NOW, c4d.BFH_LEFT, 0, 0, "立即清理一次")
        self.AddButton(ID_DIAG, c4d.BFH_LEFT, 0, 0, "诊断（写日志）")
        self.GroupEnd()

        self.AddDlgGroup(c4d.DLG_OK | c4d.DLG_CANCEL)
        return True

    def InitValues(self):
        cfg, err = core.load_config(CONFIG_PATH)
        if err:
            _LOG(err)
        self.SetBool(ID_ENABLED, bool(cfg.get("enabled", True)))
        self.SetString(ID_NAMES, "\n".join(cfg.get("names") or ["mat", "obj"]))
        self.SetString(ID_DELAY, "%g" % (float(cfg.get("delay_ms", 4000)) / 1000.0))
        return True

    def Command(self, cid, msg):
        if cid == ID_DIAG:
            diagnose(_LOG)
            c4d.gui.MessageDialog("诊断报告已写入日志：\n%s" % LOG_PATH)
            return True

        if cid == ID_CLEAN_NOW:
            cfg, err = core.load_config(CONFIG_PATH)
            if err:
                _LOG(err)
            cfg["dry_run"] = False
            roots = all_output_roots()
            _LOG("===== 手动清理（不限制时间）=====")
            _LOG("根目录=%r" % (roots,))
            res = core.cleanup(cfg, _LOG, output_resolver=lambda: roots)
            c4d.gui.MessageDialog("命中 %d，移入回收站 %d，跳过 %d"
                                  % (res.get("total", 0), res.get("deleted", 0), res.get("skipped", 0)))
            return True

        if cid == c4d.DLG_OK:
            cfg, err = core.load_config(CONFIG_PATH)
            if err:
                _LOG(err)

            cfg["enabled"] = bool(self.GetBool(ID_ENABLED))

            names = [line.strip() for line in (self.GetString(ID_NAMES) or "").splitlines() if line.strip()]
            # 去掉可能的引号/斜杠，只保留文件夹名
            cleaned = []
            for n in names:
                n = n.strip().strip('"').strip("'").rstrip("/\\")
                if n and os.sep not in n and "/" not in n:
                    cleaned.append(n)
            cfg["names"] = cleaned or ["mat", "obj"]

            try:
                seconds = float((self.GetString(ID_DELAY) or "").strip())
            except Exception:
                c4d.gui.MessageDialog("延迟时间填的数字看不懂，已按 4 秒处理。")
                seconds = 4.0
            cfg["delay_ms"] = int(max(0.5, min(600.0, seconds)) * 1000)

            try:
                core.save_config(CONFIG_PATH, cfg)
                _LOG("设置已保存: 启用=%s 名称=%r 延迟=%dms"
                     % (cfg["enabled"], cfg["names"], cfg["delay_ms"]))
            except Exception as exc:
                _LOG("设置保存失败: %r" % exc)
                c4d.gui.MessageDialog("设置保存失败：%r" % exc)
            return True

        if cid == c4d.DLG_CANCEL:
            return True

        return False


class SettingsCommand(c4d.plugins.CommandData):

    def Execute(self, doc):
        dlg = SettingsDialog()
        dlg.Open(c4d.DLG_TYPE_MODAL, CMD_PLUGIN_ID)
        return True

    def GetState(self, doc):
        return c4d.CMD_ENABLED


# ---------------------------------------------------------------- 后台守护

class CleanupRunner(c4d.plugins.MessageData):
    TICK_MS = 1000
    SWEEP_INTERVAL = 5.0

    def __init__(self):
        self._active = False
        self._deadline = 0.0
        self._retry = 0
        self._last_run = 0.0
        self._was_rendering = False
        # 状态扫描：不依赖「渲染结束消息」，靠文件时间戳判断
        self._since = time.time()          # 只清理晚于此刻产生的文件，避免清扫历史遗留
        self._last_sweep = 0.0
        self._busy_note = 0.0
        self._skip_note = 0.0
        self._prev_busy = False
        self._roots_cache = (0.0, [])
        self._roots_last_good = []

    # 常驻 1s 心跳：既是兜底触发源，也是延迟执行的计时器
    def GetTimer(self):
        return self.TICK_MS

    def CoreMessage(self, mid, bc):
        try:
            if _EVMSG_DONE is not None and mid == _EVMSG_DONE:
                self._arm("EVMSG_RAYTRACER_FINISHED")
                return True

            if mid == c4d.MSG_TIMER:
                self._watch()
                self._sweep()
                if self._active and time.time() >= self._deadline:
                    self._tick()
                return True
        except Exception as exc:
            # 绝不让后台插件把异常抛进 C4D 的消息循环
            _LOG("CoreMessage 异常: %r" % exc)
            self._active = False
        return False

    def _busy_flags(self):
        """返回 (渲染队列是否在跑, 是否有外部渲染在跑)。"""
        batch_run = False
        ext_run = False
        try:
            batch = c4d.documents.GetBatchRender()
            if batch is not None:
                rendering = bool(batch.IsRendering())
                if rendering:
                    # IsRendering 可能在队列结束后残留 True，用元素状态复核
                    count = batch.GetElementCount()
                    statuses = []
                    for i in range(count):
                        try:
                            statuses.append(batch.GetElementStatus(i))
                        except Exception:
                            pass
                    if statuses and _RM_DONE_STATES and all(s in _RM_DONE_STATES for s in statuses):
                        batch_run = False
                    else:
                        batch_run = True
        except Exception:
            pass
        try:
            ext_run = bool(c4d.CheckIsRunning(c4d.CHECKISRUNNING_EXTERNALRENDERING))
        except Exception:
            pass
        return batch_run, ext_run

    def _roots(self):
        """
        解析输出根目录。渲染队列期间活动文档是未保存的临时副本，解析结果为空，
        这时回退到「最后一次已知有效的根目录」——否则队列一结束就无处可扫。
        """
        now = time.time()
        if now - self._roots_cache[0] > 15.0:
            fresh = all_output_roots()
            if fresh:
                self._roots_last_good = fresh
                self._roots_cache = (now, fresh)
            elif self._roots_last_good:
                self._roots_cache = (now, self._roots_last_good)
            else:
                self._roots_cache = (now, [])
        return self._roots_cache[1]

    def _sweep(self):
        """
        状态扫描。渲染队列会把主线程占满，MSG_TIMER 积压到渲染结束后才一起到达，
        此时渲染状态早已是 False，等不到落沿。所以按「目录里有新文件」来判定：
        只要不在渲染，且 mat/obj 里有比本次监视起点更新的文件，就清理。
        """
        if self._active:
            return
        now = time.time()
        if now - self._last_sweep < self.SWEEP_INTERVAL:
            return
        self._last_sweep = now

        cfg, err = core.load_config(CONFIG_PATH)
        if err:
            return
        if not cfg.get("enabled", True) or not cfg.get("sweep", True):
            return

        batch_run, ext_run = self._busy_flags()
        busy = batch_run or ext_run
        if self._prev_busy and not busy:
            _LOG("渲染结束（队列=%s 外部=%s），开始扫描" % (batch_run, ext_run))
        self._prev_busy = busy

        if busy:
            if now - self._busy_note >= 60.0:
                self._busy_note = now
                _LOG("跳过扫描：仍在渲染状态（队列=%s 外部=%s）" % (batch_run, ext_run))
            return

        roots = self._roots()
        if not roots:
            if now - self._busy_note >= 60.0:
                self._busy_note = now
                _LOG("跳过扫描：没解析出输出根目录（检查渲染设置的输出路径）")
            return

        res = core.cleanup(cfg, _LOG, output_resolver=lambda: roots,
                           min_mtime=self._since, quiet=True)
        if res.get("deleted"):
            _LOG("状态扫描：根=%r 命中 %d，已处理 %d"
                 % (roots, res.get("total", 0), res.get("deleted", 0)))
            self._since = now
        elif res.get("total") and now - self._skip_note >= 60.0:
            self._skip_note = now
            _LOG("状态扫描：根=%r 命中 %d，但全部跳过（看上方跳过原因）"
                 % (roots, res.get("total", 0)))

    def _watch(self):
        try:
            running = bool(c4d.CheckIsRunning(c4d.CHECKISRUNNING_EXTERNALRENDERING))
        except Exception:
            running = False
        if running:
            self._was_rendering = True
        elif self._was_rendering:
            self._was_rendering = False
            self._arm("渲染状态落沿")

    def _arm(self, source):
        if self._active:
            return
        cfg, _err = core.load_config(CONFIG_PATH)
        if not cfg.get("enabled", True):
            return
        delay = float(cfg.get("delay_ms", 4000)) / 1000.0
        self._active = True
        self._retry = 0
        self._deadline = time.time() + delay
        _LOG("检测到渲染结束（%s），%.1f 秒后处理" % (source, delay))

    def _tick(self):
        cfg, err = core.load_config(CONFIG_PATH)
        if err:
            _LOG(err)

        if time.time() - self._last_run < float(cfg.get("cooldown_s", 10)):
            _LOG("冷却中，本轮忽略")
            self._active = False
            return

        self._last_run = time.time()
        _LOG("开始处理，原始路径=%s  解析后=%s" % (raw_output_path(), render_output_dir()))
        res = core.cleanup(cfg, _LOG, output_resolver=lambda: self._roots())

        if res.get("deleted"):
            self._since = time.time()

        if res.get("busy") and self._retry < int(cfg.get("max_retries", 5)):
            self._retry += 1
            self._deadline = time.time() + 3.0
            _LOG("仍有文件在写，3 秒后重试（第 %d 次）" % self._retry)
            return

        self._active = False


if __name__ == "__main__":
    ok_cmd = c4d.plugins.RegisterCommandPlugin(
        id=CMD_PLUGIN_ID,
        str=PLUGIN_TITLE,
        info=0,
        icon=None,
        help="渲染结束后，把输出目录下指定名称的文件夹移入回收站",
        dat=SettingsCommand(),
    )
    ok_msg = c4d.plugins.RegisterMessagePlugin(
        id=MSG_PLUGIN_ID,
        str=PLUGIN_TITLE + " (后台)",
        info=0,
        dat=CleanupRunner(),
    )
    cfg, _err = core.load_config(CONFIG_PATH)
    _LOG("插件注册：菜单=%s 后台=%s  版本=%s  C4D=%s  Python=%s"
         % (ok_cmd, ok_msg, PLUGIN_VERSION, c4d.GetC4DVersion(), sys.version.split()[0]))
    _LOG("配置路径=%s" % CONFIG_PATH)
    _LOG("当前配置=%r" % (cfg,))
