# -*- coding: utf-8 -*-
"""PDF 快速打码工具

操作:
  B        框选工具: 在页面上拖动画出打码框
  V        移动工具: 拖动空白处框选多个码, 拖动码移动, 拖动边角调整大小
  Delete   删除选中的码          右键      删除鼠标下的码
  Ctrl+Z / Ctrl+Y  撤销 / 重做   Ctrl+A    选中本页全部码
  方向键   微调选中的码 (Shift 加速)
  PageUp / PageDown  翻页        Ctrl+滚轮  缩放
  Ctrl+O 打开   Ctrl+S 保存

重新调整: 保存时会把码的位置和模糊程度存到本工具文件夹下的「打码配置」里。
之后打开原始 PDF 或 "_打码.pdf", 或者点「加载配置」, 一键恢复所有码, 拉滑块后重新保存即可。
  Ctrl+L 加载打码配置
"""
import copy
import hashlib
import json
import os
import sys
import tempfile
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import fitz  # PyMuPDF
from PIL import Image, ImageFilter, ImageTk

APP_NAME = "PDF 快速打码"
DEFAULT_STRENGTH = 5
MAX_STRENGTH = 30
EXPORT_ZOOM = 4.0          # 保存时码区域的渲染倍率 (4 = 288 dpi)
HANDLE = 6                 # 调整大小的边角感应范围 (像素)
MIN_BOX_PX = 4
META_KEY = "PDFBlurData"   # 输出 PDF 目录对象里记录打码信息的键
CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "打码配置")


# --------------------------------------------------------------------------- 模糊算法
def blur_image(img, px_per_pt, block_pt):
    """先缩小再放大 (马赛克) + 轻微高斯模糊, 字形隐约可见但无法辨认。

    block_pt 是马赛克块的大小 (PDF 点), 所以预览和保存结果一致, 与缩放倍率无关。
    """
    w, h = img.size
    if w < 1 or h < 1:
        return img
    block = max(1.0, block_pt * px_per_pt)
    sw, sh = max(1, round(w / block)), max(1, round(h / block))
    small = img.resize((sw, sh), Image.BOX)
    out = small.resize((w, h), Image.BILINEAR)
    return out.filter(ImageFilter.GaussianBlur(block * 0.2))


def block_size(ref_pt, strength):
    """ref_pt: 码下面文字的字号。默认强度 5 时, 块大小约为字号的 1/8。"""
    return ref_pt * strength * 0.025


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    try:
        with open(path, "rb") as f:
            return sha256_bytes(f.read())
    except OSError:
        return None


def read_meta(doc):
    """读取打码 PDF 里记录的打码信息, 没有则返回 None。"""
    try:
        t, v = doc.xref_get_key(doc.pdf_catalog(), META_KEY)
        if t == "string":
            meta = json.loads(v)
            if isinstance(meta, dict) and meta.get("src_sha256"):
                return meta
    except Exception:
        pass
    return None


def list_configs():
    """返回打码配置文件夹里的全部配置 [(文件路径, 配置)], 最新的在前。"""
    out = []
    if os.path.isdir(CONFIG_DIR):
        for fn in os.listdir(CONFIG_DIR):
            if fn.lower().endswith(".json"):
                cfg = read_config(os.path.join(CONFIG_DIR, fn))
                if cfg:
                    out.append((os.path.join(CONFIG_DIR, fn), cfg))
    out.sort(key=lambda x: x[1].get("time", 0), reverse=True)
    return out


def read_config(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if isinstance(cfg, dict) and cfg.get("src_sha256"):
            return cfg
    except Exception:
        pass
    return None


def find_config(sha):
    for path, cfg in list_configs():
        if cfg.get("src_sha256") == sha:
            return cfg
    return None


def find_config_by_name(name):
    """按原文件名找配置 (PDF 改过几个字重新导出后, 指纹变了但文件名通常不变), 取最新的一个。"""
    key = os.path.normcase(name)
    for path, cfg in list_configs():
        if os.path.normcase(cfg.get("src_name") or "") == key:
            return cfg
    return None


def page_sig(page):
    """页面文字指纹: 每行文字的短哈希集合 (不保存原文)。改几个字只影响个别行, 仍能认出是同一页。"""
    try:
        lines = []
        for ln in page.get_text("text").splitlines():
            ln = "".join(ln.split())
            if len(ln) >= 2:
                lines.append(hashlib.md5(ln.encode("utf-8")).hexdigest()[:8])
        return sorted(set(lines))[:200]
    except Exception:
        return []


def sig_similarity(a, b):
    if not a or not b:
        return 0.0
    a, b = set(a), set(b)
    return len(a & b) / len(a | b)


def detect_offset(cfg_sigs, cur_sigs):
    """根据文字指纹猜测页码偏移: 返回 (偏移量, 匹配页数, 参与比较的页数) 或 None。
    cfg_sigs: {配置页码: 指纹}, cur_sigs: [当前 PDF 每页指纹]"""
    pages = [p for p, sg in cfg_sigs.items() if sg]
    if not pages:
        return None
    score = {}
    for p in pages:
        for q, cs in enumerate(cur_sigs):
            sim = sig_similarity(cfg_sigs[p], cs)
            if sim >= 0.3:
                score[q - p] = score.get(q - p, 0) + sim
    if not score:
        return None
    best = max(score, key=lambda d: (score[d], -abs(d)))
    matched = sum(1 for p in pages if 0 <= p + best < len(cur_sigs)
                  and sig_similarity(cfg_sigs[p], cur_sigs[p + best]) >= 0.3)
    return best, matched, len(pages)


def page_list_text(pages):
    """[0,2,6,7,8] -> '1, 3, 7-9' (显示用, 1 开始)"""
    pages = sorted(set(pages))
    out, i = [], 0
    while i < len(pages):
        j = i
        while j + 1 < len(pages) and pages[j + 1] == pages[j] + 1:
            j += 1
        out.append(str(pages[i] + 1) if i == j else f"{pages[i] + 1}-{pages[j] + 1}")
        i = j + 1
    return ", ".join(out)


def cfg_summary(cfg):
    n = sum(len(v) for v in (cfg.get("boxes") or {}).values())
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(cfg["time"])) if cfg.get("time") else "未知"
    return f"原文件「{cfg.get('src_name')}」, {n} 处码, 模糊程度 {cfg.get('strength')}, 保存于 {when}"


def write_config(cfg):
    """每个原始 PDF 一个配置文件: 打码配置/<原文件名>_<指纹前8位>.json"""
    stem = os.path.splitext(cfg.get("src_name") or "pdf")[0]
    stem = "".join("_" if c in '\\/:*?"<>|' else c for c in stem)[:60]
    os.makedirs(CONFIG_DIR, exist_ok=True)
    path = os.path.join(CONFIG_DIR, f"{stem}_{cfg['src_sha256'][:8]}.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return path


def boxes_to_json(boxes):
    return {str(p): [[round(v, 3) for v in r] for r in rs] for p, rs in boxes.items() if rs}


def boxes_from_json(d, page_count):
    out = {}
    for p, rs in (d or {}).items():
        p = int(p)
        if 0 <= p < page_count:
            out[p] = [[float(v) for v in r[:4]] for r in rs if len(r) >= 4]
    return out


def norm_rect(x0, y0, x1, y1):
    return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]


# --------------------------------------------------------------------------- 页码对应窗口
class PageMapDialog:
    """配置套用到页数不同的 PDF 时, 选择配置的哪些页对应到当前 PDF 的哪些页。"""

    def __init__(self, parent, cfg, cfg_pages, cur_pages, detected, has_boxes):
        self.result = None
        self.boxed = sorted(int(p) for p, rs in (cfg.get("boxes") or {}).items() if rs)
        self.M, self.N = cfg_pages, cur_pages
        self.detected = detected

        w = self.win = tk.Toplevel(parent)
        w.title("套用打码配置 - 页码对应")
        w.transient(parent)
        w.resizable(False, False)
        f = ttk.Frame(w, padding=14)
        f.pack(fill=tk.BOTH, expand=True)

        ttk.Label(f, foreground="#c62828",
                  text="⚠ 当前 PDF 不是这个配置的原始文件 (可能被修改过), 请确认页码对应关系。").pack(anchor=tk.W)
        ttk.Label(f, justify=tk.LEFT, text=(
            f"配置: {cfg_summary(cfg)}\n"
            f"配置原文件共 {self.M} 页, 有码的页: 第 {page_list_text(self.boxed) or '无'} 页\n"
            f"当前 PDF 共 {self.N} 页")).pack(anchor=tk.W, pady=(8, 10))

        row = ttk.Frame(f)
        row.pack(anchor=tk.W)
        self.v_from, self.v_to, self.v_start = tk.IntVar(value=1), tk.IntVar(value=self.M), tk.IntVar(value=1)
        ttk.Label(row, text="把配置的第").pack(side=tk.LEFT)
        self._spin(row, self.v_from, self.M)
        ttk.Label(row, text="页 到 第").pack(side=tk.LEFT)
        self._spin(row, self.v_to, self.M)
        ttk.Label(row, text="页,  应用到当前 PDF 的第").pack(side=tk.LEFT)
        self._spin(row, self.v_start, self.N)
        ttk.Label(row, text="页开始").pack(side=tk.LEFT)

        row2 = ttk.Frame(f)
        row2.pack(anchor=tk.W, fill=tk.X, pady=(8, 0))
        if detected:
            d, matched, total = detected
            desc = "页码不变" if d == 0 else (f"整体往后 {d} 页" if d > 0 else f"整体往前 {-d} 页")
            ttk.Label(row2, text=f"根据页面文字自动识别: {desc} (有码的 {total} 页中 {matched} 页匹配)").pack(side=tk.LEFT)
            ttk.Button(row2, text="使用识别结果", command=self.use_detected).pack(side=tk.LEFT, padx=8)
        else:
            ttk.Label(row2, foreground="#777",
                      text="无法根据文字自动识别页码 (旧配置或扫描件), 请手动填写。").pack(side=tk.LEFT)

        ttk.Label(f, text="对应结果预览:").pack(anchor=tk.W, pady=(10, 2))
        self.preview = tk.Text(f, width=64, height=9, relief=tk.SOLID, borderwidth=1,
                               font=("Microsoft YaHei", 9))
        self.preview.pack(fill=tk.X)

        self.v_keep = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, variable=self.v_keep,
                        text="保留当前 PDF 上已有的码 (分段应用时勾选, 比如中间插入了新页)"
                        ).pack(anchor=tk.W, pady=(8, 0))
        if not has_boxes:
            self.v_keep.set(False)

        btns = ttk.Frame(f)
        btns.pack(anchor=tk.E, pady=(12, 0))
        ttk.Button(btns, text="应用", command=self.ok).pack(side=tk.LEFT, padx=4)
        ttk.Button(btns, text="取消", command=self.cancel).pack(side=tk.LEFT)

        for v in (self.v_from, self.v_to, self.v_start):
            v.trace_add("write", lambda *a: self.update_preview())
        if detected:
            self.use_detected()
        self.update_preview()
        w.bind("<Return>", lambda e: self.ok())
        w.bind("<Escape>", lambda e: self.cancel())
        w.protocol("WM_DELETE_WINDOW", self.cancel)

    def _spin(self, parent, var, maximum):
        ttk.Spinbox(parent, from_=1, to=max(1, maximum), textvariable=var, width=6,
                    justify=tk.CENTER).pack(side=tk.LEFT, padx=4)

    def use_detected(self):
        d = self.detected[0]
        first = max(1, 1 - d)                        # 配置里第一页能对应上的页
        last = min(self.M, self.N - d)
        self.v_from.set(first)
        self.v_to.set(max(first, last))
        self.v_start.set(first + d)

    def _get(self, var, default):
        try:
            return int(var.get())
        except (tk.TclError, ValueError):
            return default

    def mapping(self):
        """返回 {配置页(0开始): 当前页(0开始)}, 只包含有码且落在当前 PDF 内的页。"""
        a, b, st = self._get(self.v_from, 1), self._get(self.v_to, self.M), self._get(self.v_start, 1)
        return {p: st - 1 + (p + 1 - a) for p in self.boxed
                if a <= p + 1 <= b and 0 <= st - 1 + (p + 1 - a) < self.N}

    def update_preview(self):
        a, b, st = self._get(self.v_from, 1), self._get(self.v_to, self.M), self._get(self.v_start, 1)
        m = self.mapping()
        lines = []
        for p in self.boxed:
            if not (a <= p + 1 <= b):
                lines.append(f"配置第 {p + 1} 页  →  不在所选范围, 跳过")
            elif p in m:
                lines.append(f"配置第 {p + 1} 页  →  当前第 {m[p] + 1} 页")
            else:
                lines.append(f"配置第 {p + 1} 页  →  超出当前 PDF 页数, 忽略")
        if a > b:
            lines.insert(0, "⚠ 起始页大于结束页")
        self.preview.config(state=tk.NORMAL)
        self.preview.delete("1.0", tk.END)
        self.preview.insert("1.0", "\n".join(lines) or "(配置里没有码)")
        self.preview.config(state=tk.DISABLED)

    def ok(self):
        m = self.mapping()
        if not m:
            messagebox.showwarning(APP_NAME, "按当前设置没有任何码会被应用, 请检查页码。", parent=self.win)
            return
        self.result = (m, self.v_keep.get())
        self.win.destroy()

    def cancel(self):
        self.result = None
        self.win.destroy()

    def show(self):
        self.win.grab_set()
        self.win.focus_set()
        self.win.wait_window()
        return self.result


# --------------------------------------------------------------------------- 主程序
class App:
    def __init__(self, root):
        self.root = root
        self.doc = None
        self.pdf_bytes = None
        self.pdf_path = None
        self.src_sha = None
        self.output_path = None    # 上次保存/打开的打码文件, 作为保存的默认位置
        self.page_no = 0
        self.zoom = 1.0
        self.fit_width = True
        self.boxes = {}            # page_no -> [[x0,y0,x1,y1], ...]  单位: PDF 点 (显示方向)
        self.selected = set()      # 当前页选中码的下标
        self.tool = "draw"
        self.strength_var = tk.DoubleVar(value=DEFAULT_STRENGTH)
        self.undo_stack, self.redo_stack = [], []
        self.dirty = False

        self.base_img = None       # 当前页未打码的渲染图 (PIL)
        self.base_tk = None
        self.box_tk = []           # 防止 PhotoImage 被回收
        self.drag = None           # 当前拖动状态
        self._spans = {}           # page_no -> [(Rect, 字号)]  用于让模糊程度跟随字号
        self._sigs = {}            # page_no -> 页面文字指纹, 用于识别页码偏移

        self._build_ui()
        self._bind_keys()
        self.set_tool("draw")
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        r = self.root
        r.title(APP_NAME)
        r.geometry("1100x850")
        r.minsize(960, 500)

        bar = ttk.Frame(r, padding=(6, 4))
        bar.pack(side=tk.TOP, fill=tk.X)

        ttk.Button(bar, text="打开 PDF", width=8, command=self.open_pdf).pack(side=tk.LEFT)
        ttk.Button(bar, text="保存", width=5, command=self.save_pdf).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(bar, text="加载配置", width=8, command=self.load_config).pack(side=tk.LEFT, padx=(4, 0))
        self._sep(bar)

        self.btn_draw = ttk.Button(bar, text="框选 (B)", width=8, command=lambda: self.set_tool("draw"))
        self.btn_draw.pack(side=tk.LEFT)
        self.btn_move = ttk.Button(bar, text="移动 (V)", width=8, command=lambda: self.set_tool("move"))
        self.btn_move.pack(side=tk.LEFT, padx=(4, 0))
        self._sep(bar)

        ttk.Label(bar, text="模糊程度").pack(side=tk.LEFT)
        ttk.Scale(bar, from_=1, to=MAX_STRENGTH, length=130, orient=tk.HORIZONTAL,
                  variable=self.strength_var, command=self.on_strength).pack(side=tk.LEFT, padx=4)
        self.lbl_strength = ttk.Label(bar, width=3, text=str(DEFAULT_STRENGTH))
        self.lbl_strength.pack(side=tk.LEFT)
        self._sep(bar)

        ttk.Button(bar, text="◀", width=3, command=lambda: self.goto_page(self.page_no - 1)).pack(side=tk.LEFT)
        self.page_var = tk.StringVar(value="0")
        ent = ttk.Entry(bar, textvariable=self.page_var, width=5, justify=tk.CENTER)
        ent.pack(side=tk.LEFT, padx=2)
        ent.bind("<Return>", self._on_page_entry)
        self.lbl_pages = ttk.Label(bar, text="/ 0")
        self.lbl_pages.pack(side=tk.LEFT)
        ttk.Button(bar, text="▶", width=3, command=lambda: self.goto_page(self.page_no + 1)).pack(side=tk.LEFT, padx=(2, 0))
        self._sep(bar)

        ttk.Button(bar, text="－", width=3, command=lambda: self.set_zoom(self.zoom / 1.2)).pack(side=tk.LEFT)
        self.lbl_zoom = ttk.Label(bar, width=6, anchor=tk.CENTER, text="100%")
        self.lbl_zoom.pack(side=tk.LEFT)
        ttk.Button(bar, text="＋", width=3, command=lambda: self.set_zoom(self.zoom * 1.2)).pack(side=tk.LEFT)
        ttk.Button(bar, text="适应宽", width=6, command=self.zoom_fit).pack(side=tk.LEFT, padx=(4, 0))
        self._sep(bar)

        ttk.Button(bar, text="撤销", width=5, command=self.undo).pack(side=tk.LEFT)
        ttk.Button(bar, text="清空本页", width=8, command=self.clear_page).pack(side=tk.LEFT, padx=(4, 0))

        wrap = ttk.Frame(r)
        wrap.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.canvas = tk.Canvas(wrap, bg="#5a5a5a", highlightthickness=0)
        vs = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=self.canvas.yview)
        hs = ttk.Scrollbar(wrap, orient=tk.HORIZONTAL, command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vs.grid(row=0, column=1, sticky="ns")
        hs.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        self.status = ttk.Label(r, anchor=tk.W, padding=(8, 3))
        self.status.pack(side=tk.BOTTOM, fill=tk.X)

        c = self.canvas
        c.bind("<ButtonPress-1>", self.on_press)
        c.bind("<B1-Motion>", self.on_motion)
        c.bind("<ButtonRelease-1>", self.on_release)
        c.bind("<Button-3>", self.on_right_click)
        c.bind("<Motion>", self.on_hover)
        c.bind("<MouseWheel>", self.on_wheel)
        c.bind("<Configure>", self.on_canvas_resize)

    def _sep(self, bar):
        ttk.Separator(bar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=5)

    def _bind_keys(self):
        r = self.root

        def k(func):
            def handler(e):
                if isinstance(e.widget, (tk.Entry, ttk.Entry)):
                    return None
                func(e)
                return "break"
            return handler

        for key in ("v", "V"):
            r.bind(f"<KeyPress-{key}>", k(lambda e: self.set_tool("move")))
        for key in ("b", "B"):
            r.bind(f"<KeyPress-{key}>", k(lambda e: self.set_tool("draw")))
        r.bind("<Delete>", k(lambda e: self.delete_selected()))
        r.bind("<BackSpace>", k(lambda e: self.delete_selected()))
        r.bind("<Escape>", k(lambda e: self._select(set())))
        r.bind("<Control-z>", k(lambda e: self.undo()))
        r.bind("<Control-Z>", k(lambda e: self.undo()))
        r.bind("<Control-y>", k(lambda e: self.redo()))
        r.bind("<Control-Y>", k(lambda e: self.redo()))
        r.bind("<Control-a>", k(lambda e: self.select_all()))
        r.bind("<Control-o>", lambda e: self.open_pdf())
        r.bind("<Control-s>", lambda e: self.save_pdf())
        r.bind("<Control-l>", lambda e: self.load_config())
        r.bind("<Prior>", k(lambda e: self.goto_page(self.page_no - 1)))
        r.bind("<Next>", k(lambda e: self.goto_page(self.page_no + 1)))
        for key, dx, dy in (("Left", -1, 0), ("Right", 1, 0), ("Up", 0, -1), ("Down", 0, 1)):
            r.bind(f"<{key}>", k(lambda e, dx=dx, dy=dy: self.nudge(dx, dy, 1)))
            r.bind(f"<Shift-{key}>", k(lambda e, dx=dx, dy=dy: self.nudge(dx, dy, 10)))

    # ------------------------------------------------------------------ 文件
    def open_pdf(self, path=None):
        if not self._confirm_discard():
            return
        if not path:
            path = filedialog.askopenfilename(title="选择要打码的 PDF (原始文件或打码后的文件都可以)",
                                              filetypes=[("PDF 文件", "*.pdf"), ("所有文件", "*.*")])
        if not path:
            return
        loaded = self._load(path)
        if not loaded:
            return
        doc, data, password = loaded
        meta = read_meta(doc)
        if meta:
            # 打开的是打码后的文件: 找回原始 PDF, 用配置恢复所有码
            cfg = find_config(meta["src_sha256"]) or meta
            orig = self._find_original(cfg, os.path.dirname(path), exclude=path)
            orig_loaded = self._load_original(orig, doc.page_count) if orig else None
            if orig_loaded:
                self._set_doc(orig, *orig_loaded, cfg=cfg, output_path=path)
            else:
                messagebox.showwarning(
                    APP_NAME, "没有找到原始 PDF, 将直接打开这个已打码的文件。\n"
                              "可以继续加新的码, 但之前的码已经无法调整。")
                self._set_doc(path, doc, data, password)
            return
        # 打开的是原始文件: 有配置就一键加载
        cfg = find_config(sha256_bytes(data))
        if cfg and cfg.get("boxes"):
            if not messagebox.askyesno(APP_NAME, f"找到这个 PDF 的打码配置:\n{cfg_summary(cfg)}\n\n加载吗?"):
                cfg = None
            self._set_doc(path, doc, data, password, cfg=cfg)
            return
        self._set_doc(path, doc, data, password)
        # 没有完全匹配的配置, 但有同名文件的配置 (PDF 可能改过几个字重新导出了)
        cfg = find_config_by_name(os.path.basename(path))
        if cfg and cfg.get("boxes") and messagebox.askyesno(
                APP_NAME, f"找到同名文件的打码配置:\n{cfg_summary(cfg)}\n\n加载吗?"):
            self._apply_foreign(cfg, confirmed=True)

    def load_config(self):
        """「加载配置」按钮: 选择一个打码配置。
        已打开 PDF 时直接套用到当前 PDF (不是原始文件时提醒); 没打开时自动打开配置对应的原始 PDF。"""
        cp = filedialog.askopenfilename(title="选择打码配置", initialdir=CONFIG_DIR if os.path.isdir(CONFIG_DIR) else None,
                                        filetypes=[("打码配置", "*.json")])
        if not cp:
            return
        cfg = read_config(cp)
        if not cfg:
            messagebox.showerror(APP_NAME, "这不是有效的打码配置文件。")
            return
        if self.doc:
            if self.src_sha == cfg["src_sha256"]:   # 当前打开的就是原始 PDF
                self._apply_cfg(cfg)
                return
            self._apply_foreign(cfg)
            return
        orig = self._find_original(cfg, os.path.dirname(cfg.get("src_path") or cp))
        loaded = self._load_original(orig, None) if orig else None
        if loaded:
            self._set_doc(orig, *loaded, cfg=cfg, output_path=cfg.get("output"))

    def _apply_foreign(self, cfg, confirmed=False):
        """把配置套用到非原始的 PDF。页数不同或识别出页码偏移时, 弹出页码对应窗口。"""
        self.root.config(cursor="watch")
        self.root.update()
        try:
            cfg_sigs, cfg_pages = self._cfg_page_info(cfg)
            cur_sigs = [self.cur_sig(i) for i in range(self.doc.page_count)] if cfg_sigs else []
            detected = detect_offset(cfg_sigs, cur_sigs) if cfg_sigs else None
        finally:
            self.root.config(cursor="")
        if cfg_pages != self.doc.page_count or (detected and detected[0] != 0):
            res = PageMapDialog(self.root, cfg, cfg_pages, self.doc.page_count, detected,
                                any(self.boxes.values())).show()
            if res:
                self._apply_cfg(cfg, foreign=True, page_map=res[0], keep=res[1])
            return
        if confirmed or messagebox.askyesno(
                APP_NAME, f"⚠ 当前 PDF 不是这个配置的原始文件 (可能被修改过)。\n\n"
                          f"配置: {cfg_summary(cfg)}\n\n"
                          f"码会按原来的位置套用到当前 PDF, 请检查位置是否对得上。\n\n仍然应用吗?"):
            self._apply_cfg(cfg, foreign=True)

    def cur_sig(self, pno):
        if pno not in self._sigs:
            self._sigs[pno] = page_sig(self.doc[pno])
        return self._sigs[pno]

    def _cfg_page_info(self, cfg):
        """配置的 (每个有码页的文字指纹, 原文件页数)。
        旧配置没有指纹时, 尝试从原始 PDF 或上次输出的打码 PDF 现算 (打码 PDF 只缺被码掉的字, 不影响识别)。"""
        boxed = [int(p) for p, rs in (cfg.get("boxes") or {}).items() if rs]
        sigs = {int(p): v for p, v in (cfg.get("page_sigs") or {}).items()}
        pages = cfg.get("page_count")
        if not sigs:
            for cand in (cfg.get("src_path"), cfg.get("output")):
                if not cand or not os.path.isfile(cand):
                    continue
                if cand == cfg.get("src_path") and sha256_file(cand) != cfg["src_sha256"]:
                    continue   # 原文件已经被改过了, 不能用来识别
                try:
                    d = fitz.open(cand)
                    if d.needs_pass:
                        continue
                    sigs = {p: page_sig(d[p]) for p in boxed if p < d.page_count}
                    pages = pages or d.page_count
                    break
                except Exception:
                    continue
        if not pages:
            pages = max(boxed) + 1 if boxed else 1
        return sigs, pages

    def _set_doc(self, path, doc, data, password, cfg=None, output_path=None):
        self.dirty = False
        self.doc, self.pdf_bytes, self.pdf_path, self.pdf_password = doc, data, path, password
        self.src_sha = sha256_bytes(data)
        self.output_path = output_path
        self.boxes, self.selected = {}, set()
        self._spans = {}
        self._sigs = {}
        self.undo_stack, self.redo_stack = [], []
        self.page_no = 0
        self.fit_width = True
        self.lbl_pages.config(text=f"/ {doc.page_count}")
        if cfg:
            self._apply_cfg(cfg, render=False)
        if output_path:
            self.output_path = output_path
        self._update_title()
        self.render_page()

    def _apply_cfg(self, cfg, render=True, foreign=False, page_map=None, keep=False):
        """把配置里的码套用到当前 PDF。
        foreign: 当前 PDF 不是配置的原始文件; page_map: {配置页: 当前页}; keep: 保留已有的码。"""
        if render:
            self._push_undo()   # 套用配置可以撤销
        N = self.doc.page_count
        boxes = copy.deepcopy(self.boxes) if keep else {}
        for pno, rects in boxes_from_json(cfg.get("boxes"), 10 ** 9).items():
            tno = page_map.get(pno) if page_map is not None else pno
            if tno is None or not (0 <= tno < N):
                continue
            pr = self.doc[tno].rect   # 页面尺寸变了的话, 裁到页面范围内
            rs = [[max(0, r[0]), max(0, r[1]), min(pr.width, r[2]), min(pr.height, r[3])] for r in rects]
            rs = [r for r in rs if r[2] - r[0] > 0.5 and r[3] - r[1] > 0.5]
            if rs:
                boxes.setdefault(tno, []).extend(rs)
        self.boxes = {p: rs for p, rs in boxes.items() if rs}
        self.selected = set()
        if cfg.get("strength"):
            self.strength_var.set(max(1, min(MAX_STRENGTH, int(cfg["strength"]))))
            self.lbl_strength.config(text=str(self.strength()))
        # 默认保存位置: 原始文件 -> 上次的输出; 套用到其它 PDF 时, 文件名相同才沿用
        if cfg.get("output") and (not foreign or os.path.normcase(cfg.get("src_name") or "")
                                  == os.path.normcase(os.path.basename(self.pdf_path))):
            self.output_path = cfg["output"]
        if foreign:
            self._mark_dirty()
        if render:
            first = min(self.boxes) if self.boxes else self.page_no
            if page_map and first != self.page_no:   # 跳到第一个有码的页
                self.page_no = first
                self.render_page()
            else:
                self.redraw_boxes()
        n = sum(len(v) for v in self.boxes.values())
        tip = (f"  (⚠ 不是原始 PDF, 有码的页: 第 {page_list_text(self.boxes)} 页, 请检查码的位置)"
               if foreign else "")
        self.status.config(text=f"已加载打码配置: {n} 处码, 模糊程度 {self.strength()}。"
                                f"拖动滑块调整后 Ctrl+S 保存即可。{tip}")

    def _load_original(self, orig, page_count):
        loaded = self._load(orig)
        if loaded and page_count is not None and loaded[0].page_count != page_count:
            messagebox.showerror(APP_NAME, "所选原始 PDF 的页数和打码文件不一致, 无法恢复。")
            return None
        return loaded

    def _load(self, path):
        """读取 PDF 文件, 返回 (doc, bytes, password) 或 None。"""
        try:
            with open(path, "rb") as f:
                data = f.read()
            doc = fitz.open(stream=data, filetype="pdf")
        except Exception as ex:
            messagebox.showerror(APP_NAME, f"无法打开文件:\n{path}\n{ex}")
            return None
        password = None
        if doc.needs_pass:
            password = simpledialog.askstring(APP_NAME, f"{os.path.basename(path)} 需要密码:",
                                              show="*", parent=self.root)
            if not password or not doc.authenticate(password):
                messagebox.showerror(APP_NAME, "密码错误")
                return None
        return doc, data, password

    def _find_original(self, cfg, search_dir, exclude=None):
        """找到配置对应的原始 PDF: 配置里记录的路径 -> 同一文件夹同名文件 -> 让用户选择。"""
        sha, name = cfg["src_sha256"], cfg.get("src_name") or ""
        for cand in (cfg.get("src_path"), os.path.join(search_dir, name) if name else None):
            if cand and os.path.isfile(cand) and cand != exclude and sha256_file(cand) == sha:
                return cand
        n = sum(len(v) for v in (cfg.get("boxes") or {}).values())
        if not messagebox.askyesno(
                APP_NAME, f"打码配置共 {n} 处码, 需要未打码的原始 PDF:\n「{name}」\n\n"
                          f"在原来的位置没找到 (可能被移动或改名了), 现在手动选择吗?"):
            return None
        cand = filedialog.askopenfilename(title=f"选择原始 PDF: {name}", initialfile=name,
                                          initialdir=search_dir if os.path.isdir(search_dir) else None,
                                          filetypes=[("PDF 文件", "*.pdf"), ("所有文件", "*.*")])
        if not cand:
            return None
        if sha256_file(cand) != sha:
            if not messagebox.askyesno(APP_NAME, "所选文件和当初打码用的原始文件不一致 (可能被修改过),\n"
                                                 "码的位置可能对不上。仍然使用吗?"):
                return None
        return cand

    def save_pdf(self):
        if not self.doc:
            return
        total = sum(len(v) for v in self.boxes.values())
        if total == 0:
            if not messagebox.askyesno(APP_NAME, "还没有任何码, 仍然保存吗?"):
                return
        if self.output_path:
            init_dir, init_file = os.path.split(self.output_path)
        else:
            base, _ = os.path.splitext(self.pdf_path)
            init_dir, init_file = os.path.dirname(self.pdf_path), os.path.basename(base) + "_打码.pdf"
        out = filedialog.asksaveasfilename(
            title="保存打码后的 PDF", defaultextension=".pdf",
            initialdir=init_dir, initialfile=init_file,
            filetypes=[("PDF 文件", "*.pdf")])
        if not out:
            return
        if os.path.normcase(os.path.abspath(out)) == os.path.normcase(os.path.abspath(self.pdf_path)):
            if not messagebox.askyesno(APP_NAME, "这会覆盖原始 PDF!\n覆盖后原文就没了, 以后无法再调整模糊程度。\n确定覆盖吗?"):
                return
        self.root.config(cursor="watch")
        self.status.config(text="正在保存...")
        self.root.update()
        try:
            self._export(out)
        except Exception as ex:
            messagebox.showerror(APP_NAME, f"保存失败:\n{ex}")
            return
        finally:
            self.root.config(cursor="")
            self._update_status()
        self.output_path = out
        cfg_note = ""
        try:
            cp = write_config({"v": 1, "src_name": os.path.basename(self.pdf_path),
                               "src_path": os.path.abspath(self.pdf_path), "src_sha256": self.src_sha,
                               "output": os.path.abspath(out), "strength": self.strength(),
                               "boxes": boxes_to_json(self.boxes), "time": time.time(),
                               "page_count": self.doc.page_count,
                               "page_sigs": {str(p): self.cur_sig(p) for p, rs in self.boxes.items() if rs}})
            cfg_note = f"\n\n打码配置: {cp}"
        except Exception as ex:
            cfg_note = f"\n\n(打码配置保存失败: {ex})"
        self.dirty = False
        self._update_title()
        messagebox.showinfo(APP_NAME, f"已保存 ({total} 处打码, 模糊程度 {self.strength()}):\n{out}{cfg_note}")

    def _export(self, out_path):
        doc = fitz.open(stream=self.pdf_bytes, filetype="pdf")
        if self.pdf_password:
            doc.authenticate(self.pdf_password)
        strength = self.strength()
        for pno, rects in self.boxes.items():
            if not rects:
                continue
            page = doc[pno]
            # 码的坐标是"显示方向"的, 先换算到未旋转的页面坐标, 然后暂时取消旋转处理
            derot = page.derotation_matrix
            rot = page.rotation
            urects = [fitz.Rect(r) * derot for r in rects]
            blocks = [block_size(self.ref_size(pno, r), strength) for r in rects]
            if rot:
                page.set_rotation(0)
            mat = fitz.Matrix(EXPORT_ZOOM, EXPORT_ZOOM)
            patches = []
            for ur, block in zip(urects, blocks):
                ur = ur & page.rect
                if ur.is_empty:
                    continue
                pix = page.get_pixmap(matrix=mat, clip=ur, alpha=False)
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                img = blur_image(img, EXPORT_ZOOM, block)
                patches.append((ur, img))
            # 删除码下面的真实内容 (文字/图片像素), 防止复制或提取出原文
            for ur, _ in patches:
                page.add_redact_annot(ur, fill=False)
            page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS,
                                  graphics=fitz.PDF_REDACT_LINE_ART_NONE)
            for ur, img in patches:
                tmp = tempfile.SpooledTemporaryFile()
                img.save(tmp, format="PNG", optimize=True)
                tmp.seek(0)
                page.insert_image(ur, stream=tmp.read(), keep_proportion=False, overlay=True)
            if rot:
                page.set_rotation(rot)

        # 记录打码信息 (只有坐标/模糊程度/原文件名和指纹, 不含原文), 以便以后重新调整
        meta = {"v": 1, "src_name": os.path.basename(self.pdf_path), "src_sha256": self.src_sha,
                "strength": strength, "boxes": boxes_to_json(self.boxes)}
        doc.xref_set_key(doc.pdf_catalog(), META_KEY, fitz.get_pdf_str(json.dumps(meta)))

        # 先写到临时文件再替换, 允许覆盖原文件
        d = os.path.dirname(os.path.abspath(out_path))
        fd, tmp_path = tempfile.mkstemp(suffix=".pdf", dir=d)
        os.close(fd)
        try:
            doc.save(tmp_path, garbage=3, deflate=True)
            doc.close()
            os.replace(tmp_path, out_path)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def _confirm_discard(self):
        if self.dirty:
            return messagebox.askyesno(APP_NAME, "当前打码还没有保存, 确定放弃吗?")
        return True

    def on_close(self):
        if self._confirm_discard():
            self.root.destroy()

    def _update_title(self):
        if self.pdf_path:
            star = "* " if self.dirty else ""
            self.root.title(f"{star}{os.path.basename(self.pdf_path)} - {APP_NAME}")
        else:
            self.root.title(APP_NAME)

    # ------------------------------------------------------------------ 渲染
    def page_boxes(self):
        return self.boxes.setdefault(self.page_no, [])

    def render_page(self):
        """重新渲染底图 (翻页/缩放时调用)。"""
        c = self.canvas
        c.delete("all")
        self.box_tk = []
        if not self.doc:
            c.create_text(c.winfo_width() // 2 or 500, 300, fill="#ddd", font=("Microsoft YaHei", 14),
                          text="点击「打开 PDF」或按 Ctrl+O 选择文件")
            self._update_status()
            return
        page = self.doc[self.page_no]
        if self.fit_width:
            avail = max(200, c.winfo_width() - 40)
            self.zoom = max(0.2, min(5.0, avail / page.rect.width))
        pix = page.get_pixmap(matrix=fitz.Matrix(self.zoom, self.zoom), alpha=False)
        self.base_img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        self.base_tk = ImageTk.PhotoImage(self.base_img)
        self.ox = max(20, (c.winfo_width() - pix.width) // 2)
        self.oy = 20
        c.create_image(self.ox, self.oy, image=self.base_tk, anchor=tk.NW, tags=("page",))
        c.configure(scrollregion=(0, 0, self.ox + pix.width + 20, self.oy + pix.height + 20))
        self.page_var.set(str(self.page_no + 1))
        self.lbl_zoom.config(text=f"{round(self.zoom * 100)}%")
        self.redraw_boxes()

    def redraw_boxes(self):
        """重新绘制当前页所有码 (改模糊程度/移动码时调用, 只处理码区域, 很快)。"""
        c = self.canvas
        c.delete("box")
        self.box_tk = []
        if not self.doc or self.base_img is None:
            return
        z, s = self.zoom, self.strength()
        W, H = self.base_img.size
        for i, r in enumerate(self.page_boxes()):
            x0, y0, x1, y1 = (max(0, round(r[0] * z)), max(0, round(r[1] * z)),
                              min(W, round(r[2] * z)), min(H, round(r[3] * z)))
            if x1 - x0 >= 1 and y1 - y0 >= 1:
                block = block_size(self.ref_size(self.page_no, r), s)
                patch = blur_image(self.base_img.crop((x0, y0, x1, y1)), z, block)
                ph = ImageTk.PhotoImage(patch)
                self.box_tk.append(ph)
                c.create_image(self.ox + x0, self.oy + y0, image=ph, anchor=tk.NW, tags=("box",))
            sel = i in self.selected
            if self.tool == "move" or sel:
                cx0, cy0, cx1, cy1 = self.to_canvas(r)
                c.create_rectangle(cx0, cy0, cx1, cy1, width=2 if sel else 1,
                                   outline="#1e88ff" if sel else "#ff9800",
                                   dash=() if sel else (4, 3), tags=("box",))
                if sel and len(self.selected) == 1:
                    for hx, hy in ((cx0, cy0), (cx1, cy0), (cx0, cy1), (cx1, cy1)):
                        c.create_rectangle(hx - 4, hy - 4, hx + 4, hy + 4, fill="white",
                                           outline="#1e88ff", tags=("box",))
        self._update_status()

    def _update_status(self):
        if not self.doc:
            self.status.config(text="B 框选  ·  V 移动/框选多个码  ·  Delete 删除  ·  右键删除  ·  Ctrl+Z 撤销  ·  Ctrl+S 保存")
            return
        n = len(self.page_boxes())
        total = sum(len(v) for v in self.boxes.values())
        tool = "框选工具: 拖动画码" if self.tool == "draw" else "移动工具: 拖码移动 / 拖边角缩放 / 拖空白处多选"
        self.status.config(text=f"{tool}    |    本页 {n} 个码, 全部 {total} 个, 已选 {len(self.selected)}"
                                f"    |    Delete 删除 · 右键删除 · Ctrl+Z 撤销 · 方向键微调")

    # ------------------------------------------------------------------ 字号估计
    def spans(self, pno):
        if pno not in self._spans:
            out = []
            try:
                for b in self.doc[pno].get_text("dict")["blocks"]:
                    for line in b.get("lines", []):
                        for sp in line["spans"]:
                            if sp["text"].strip() and sp["size"] > 0:
                                out.append((fitz.Rect(sp["bbox"]), sp["size"]))
            except Exception:
                pass
            self._spans[pno] = out
        return self._spans[pno]

    def ref_size(self, pno, r):
        """码下面文字的字号 (取重叠文字的中位数); 没有文字层 (扫描件/图片) 时按框的高度估算。"""
        ur = fitz.Rect(r) * self.doc[pno].derotation_matrix
        sizes = []
        for bb, size in self.spans(pno):
            inter = bb & ur
            if not inter.is_empty and inter.height >= 0.3 * bb.height:
                sizes.append(size)
        if sizes:
            sizes.sort()
            return sizes[len(sizes) // 2]
        return max(4.0, min(ur.width, ur.height, 40.0) * 0.8)

    # ------------------------------------------------------------------ 坐标
    def to_canvas(self, r):
        z = self.zoom
        return (self.ox + r[0] * z, self.oy + r[1] * z, self.ox + r[2] * z, self.oy + r[3] * z)

    def to_pdf(self, cx, cy):
        return ((cx - self.ox) / self.zoom, (cy - self.oy) / self.zoom)

    def event_xy(self, e):
        return self.canvas.canvasx(e.x), self.canvas.canvasy(e.y)

    def clamp_rect(self, r):
        pr = self.doc[self.page_no].rect
        x0, y0, x1, y1 = norm_rect(*r)
        return [max(0, x0), max(0, y0), min(pr.width, x1), min(pr.height, y1)]

    def hit_box(self, cx, cy):
        """返回鼠标下最上层的码下标。"""
        for i in range(len(self.page_boxes()) - 1, -1, -1):
            x0, y0, x1, y1 = self.to_canvas(self.page_boxes()[i])
            if x0 - 2 <= cx <= x1 + 2 and y0 - 2 <= cy <= y1 + 2:
                return i
        return None

    def hit_handle(self, cx, cy):
        """单选时返回 (下标, 拖动的边) 用于调整大小。"""
        if len(self.selected) != 1:
            return None
        i = next(iter(self.selected))
        x0, y0, x1, y1 = self.to_canvas(self.page_boxes()[i])
        if not (x0 - HANDLE <= cx <= x1 + HANDLE and y0 - HANDLE <= cy <= y1 + HANDLE):
            return None
        edges = ""
        if abs(cy - y0) <= HANDLE:
            edges += "n"
        elif abs(cy - y1) <= HANDLE:
            edges += "s"
        if abs(cx - x0) <= HANDLE:
            edges += "w"
        elif abs(cx - x1) <= HANDLE:
            edges += "e"
        return (i, edges) if edges else None

    # ------------------------------------------------------------------ 鼠标
    def on_press(self, e):
        if not self.doc:
            self.open_pdf()
            return
        self.canvas.focus_set()
        cx, cy = self.event_xy(e)
        if self.tool == "draw":
            self.drag = {"mode": "new", "start": (cx, cy)}
            self.canvas.create_rectangle(cx, cy, cx, cy, outline="#1e88ff", dash=(4, 3), width=1.5, tags=("rubber",))
            return
        # 移动工具
        h = self.hit_handle(cx, cy)
        if h:
            i, edges = h
            self.drag = {"mode": "resize", "pushed": False, "index": i, "edges": edges,
                         "orig": list(self.page_boxes()[i]), "start": (cx, cy)}
            return
        i = self.hit_box(cx, cy)
        if i is not None:
            if e.state & 0x0001:            # Shift: 加选/减选
                self._select(self.selected ^ {i})
                return
            if i not in self.selected:
                self._select({i})
            self.drag = {"mode": "move", "pushed": False, "start": (cx, cy),
                         "orig": {j: list(self.page_boxes()[j]) for j in self.selected}}
            return
        # 空白处: 拖出选择框
        if not (e.state & 0x0001):
            self._select(set())
        self.drag = {"mode": "marquee", "start": (cx, cy), "base": set(self.selected)}
        self.canvas.create_rectangle(cx, cy, cx, cy, outline="#1e88ff", fill="#1e88ff",
                                     stipple="gray25", tags=("rubber",))

    def on_motion(self, e):
        if not self.drag:
            return
        cx, cy = self.event_xy(e)
        sx, sy = self.drag["start"]
        mode = self.drag["mode"]
        if mode in ("new", "marquee"):
            self.canvas.coords("rubber", sx, sy, cx, cy)
            if mode == "marquee":
                a = norm_rect(sx, sy, cx, cy)
                hit = set()
                for i, r in enumerate(self.page_boxes()):
                    x0, y0, x1, y1 = self.to_canvas(r)
                    if x0 < a[2] and x1 > a[0] and y0 < a[3] and y1 > a[1]:
                        hit.add(i)
                new_sel = self.drag["base"] | hit
                if new_sel != self.selected:
                    self.selected = new_sel
                    self.redraw_boxes()
                    self.canvas.tag_raise("rubber")
            return
        dx, dy = (cx - sx) / self.zoom, (cy - sy) / self.zoom
        if not self.drag["pushed"]:
            if abs(cx - sx) < 2 and abs(cy - sy) < 2:
                return
            self._push_undo()
            self.drag["pushed"] = True
        boxes = self.page_boxes()
        pr = self.doc[self.page_no].rect
        if mode == "move":
            # 整组移动, 不超出页面
            orig = self.drag["orig"].values()
            dx = max(dx, -min(r[0] for r in orig)); dx = min(dx, pr.width - max(r[2] for r in orig))
            dy = max(dy, -min(r[1] for r in orig)); dy = min(dy, pr.height - max(r[3] for r in orig))
            for j, r in self.drag["orig"].items():
                boxes[j] = [r[0] + dx, r[1] + dy, r[2] + dx, r[3] + dy]
        elif mode == "resize":
            r = list(self.drag["orig"])
            ed = self.drag["edges"]
            if "w" in ed: r[0] += dx
            if "e" in ed: r[2] += dx
            if "n" in ed: r[1] += dy
            if "s" in ed: r[3] += dy
            boxes[self.drag["index"]] = self.clamp_rect(r)
        self._mark_dirty()
        self.redraw_boxes()

    def on_release(self, e):
        if not self.drag:
            return
        mode = self.drag["mode"]
        cx, cy = self.event_xy(e)
        sx, sy = self.drag["start"]
        self.canvas.delete("rubber")
        self.drag = None
        if mode == "new":
            if abs(cx - sx) >= MIN_BOX_PX and abs(cy - sy) >= MIN_BOX_PX:
                p0, p1 = self.to_pdf(sx, sy), self.to_pdf(cx, cy)
                r = self.clamp_rect([p0[0], p0[1], p1[0], p1[1]])
                if r[2] - r[0] > 0.5 and r[3] - r[1] > 0.5:
                    self._push_undo()
                    self.page_boxes().append(r)
                    self.selected = set()
                    self._mark_dirty()
            self.redraw_boxes()
        elif mode == "resize":
            i = next(iter(self.selected))
            r = self.page_boxes()[i]
            if (r[2] - r[0]) * self.zoom < 2 or (r[3] - r[1]) * self.zoom < 2:
                del self.page_boxes()[i]
                self.selected = set()
            self.redraw_boxes()
        else:
            self.redraw_boxes()

    def on_right_click(self, e):
        if not self.doc:
            return
        i = self.hit_box(*self.event_xy(e))
        if i is not None:
            self._push_undo()
            del self.page_boxes()[i]
            self.selected = set()
            self._mark_dirty()
            self.redraw_boxes()

    def on_hover(self, e):
        if not self.doc or self.drag:
            return
        cx, cy = self.event_xy(e)
        cur = "crosshair" if self.tool == "draw" else "arrow"
        if self.tool == "move":
            h = self.hit_handle(cx, cy)
            if h:
                cur = {"n": "sb_v_double_arrow", "s": "sb_v_double_arrow",
                       "w": "sb_h_double_arrow", "e": "sb_h_double_arrow",
                       "nw": "size_nw_se", "se": "size_nw_se",
                       "ne": "size_ne_sw", "sw": "size_ne_sw"}.get(h[1], "fleur")
            elif self.hit_box(cx, cy) is not None:
                cur = "fleur"
        if str(self.canvas.cget("cursor")) != cur:
            self.canvas.config(cursor=cur)

    def on_wheel(self, e):
        if e.state & 0x0004:  # Ctrl + 滚轮缩放
            self.set_zoom(self.zoom * (1.1 if e.delta > 0 else 1 / 1.1))
        elif e.state & 0x0001:
            self.canvas.xview_scroll(-1 if e.delta > 0 else 1, "units")
        else:
            self.canvas.yview_scroll(-3 if e.delta > 0 else 3, "units")

    def on_canvas_resize(self, e):
        if self.fit_width or not self.doc:
            if getattr(self, "_resize_job", None):
                self.root.after_cancel(self._resize_job)
            self._resize_job = self.root.after(120, self.render_page)

    # ------------------------------------------------------------------ 操作
    def set_tool(self, tool):
        self.tool = tool
        self.btn_draw.state(["pressed"] if tool == "draw" else ["!pressed"])
        self.btn_move.state(["pressed"] if tool == "move" else ["!pressed"])
        if tool == "draw":
            self.selected = set()
        self.canvas.config(cursor="crosshair" if tool == "draw" else "arrow")
        self.redraw_boxes()
        self._update_status()

    def strength(self):
        return int(round(self.strength_var.get()))

    def on_strength(self, _=None):
        v = self.strength()
        if self.lbl_strength.cget("text") != str(v):
            self.lbl_strength.config(text=str(v))
            if self.doc and any(self.boxes.values()):
                self._mark_dirty()
            self.redraw_boxes()

    def goto_page(self, n):
        if not self.doc:
            return
        n = max(0, min(self.doc.page_count - 1, n))
        if n != self.page_no:
            self.page_no = n
            self.selected = set()
            self.render_page()
            self.canvas.yview_moveto(0)
        else:
            self.page_var.set(str(n + 1))

    def _on_page_entry(self, _):
        try:
            self.goto_page(int(self.page_var.get()) - 1)
        except ValueError:
            self.page_var.set(str(self.page_no + 1))
        self.canvas.focus_set()

    def set_zoom(self, z):
        if not self.doc:
            return
        self.fit_width = False
        self.zoom = max(0.2, min(5.0, z))
        self.render_page()

    def zoom_fit(self):
        self.fit_width = True
        self.render_page()

    def _select(self, sel):
        self.selected = set(sel)
        self.redraw_boxes()

    def select_all(self):
        if self.doc:
            if self.tool != "move":
                self.set_tool("move")
            self._select(range(len(self.page_boxes())))

    def delete_selected(self):
        if not self.selected:
            return
        self._push_undo()
        self.boxes[self.page_no] = [r for i, r in enumerate(self.page_boxes()) if i not in self.selected]
        self.selected = set()
        self._mark_dirty()
        self.redraw_boxes()

    def nudge(self, dx, dy, step):
        if not self.selected:
            if dx or dy:
                # 没有选中时, 左右键翻页
                if dx:
                    self.goto_page(self.page_no + dx)
                elif dy:
                    self.canvas.yview_scroll(dy * 3, "units")
            return
        self._push_undo(merge_key=("nudge", self.page_no, frozenset(self.selected)))
        pr = self.doc[self.page_no].rect
        d = step / self.zoom
        boxes = self.page_boxes()
        sel = [boxes[i] for i in self.selected]
        mx = dx * d; my = dy * d
        mx = max(mx, -min(r[0] for r in sel)); mx = min(mx, pr.width - max(r[2] for r in sel))
        my = max(my, -min(r[1] for r in sel)); my = min(my, pr.height - max(r[3] for r in sel))
        for i in self.selected:
            r = boxes[i]
            boxes[i] = [r[0] + mx, r[1] + my, r[2] + mx, r[3] + my]
        self._mark_dirty()
        self.redraw_boxes()

    def clear_page(self):
        if self.doc and self.page_boxes():
            self._push_undo()
            self.boxes[self.page_no] = []
            self.selected = set()
            self._mark_dirty()
            self.redraw_boxes()

    # ------------------------------------------------------------------ 撤销
    def _push_undo(self, merge_key=None):
        if merge_key is not None and getattr(self, "_last_merge", None) == merge_key:
            return  # 连续微调合并为一步
        self._last_merge = merge_key
        self.undo_stack.append((copy.deepcopy(self.boxes), self.page_no))
        if len(self.undo_stack) > 200:
            self.undo_stack.pop(0)
        self.redo_stack.clear()

    def _restore(self, src, dst):
        if not src:
            return
        dst.append((copy.deepcopy(self.boxes), self.page_no))
        self.boxes, page = src.pop()
        self._last_merge = None
        self.selected = set()
        self._mark_dirty()
        if page != self.page_no:
            self.page_no = page
            self.render_page()
        else:
            self.redraw_boxes()

    def undo(self):
        self._restore(self.undo_stack, self.redo_stack)

    def redo(self):
        self._restore(self.redo_stack, self.undo_stack)

    def _mark_dirty(self):
        if not self.dirty:
            self.dirty = True
            self._update_title()


def main():
    try:  # 高分屏下界面清晰
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    app = App(root)
    path = sys.argv[1] if len(sys.argv) > 1 else None
    if path and os.path.isfile(path):
        root.after(100, lambda: app.open_pdf(path))
    else:
        root.after(200, app.open_pdf)   # 启动后直接选择 PDF
    root.mainloop()


if __name__ == "__main__":
    main()
