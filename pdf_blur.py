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
"""
import copy
import os
import sys
import tempfile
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


def norm_rect(x0, y0, x1, y1):
    return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]


# --------------------------------------------------------------------------- 主程序
class App:
    def __init__(self, root):
        self.root = root
        self.doc = None
        self.pdf_bytes = None
        self.pdf_path = None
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
            path = filedialog.askopenfilename(title="选择要打码的 PDF",
                                              filetypes=[("PDF 文件", "*.pdf"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "rb") as f:
                data = f.read()
            doc = fitz.open(stream=data, filetype="pdf")
        except Exception as ex:
            messagebox.showerror(APP_NAME, f"无法打开文件:\n{ex}")
            return
        password = None
        if doc.needs_pass:
            password = simpledialog.askstring(APP_NAME, "该 PDF 需要密码:", show="*", parent=self.root)
            if not password or not doc.authenticate(password):
                messagebox.showerror(APP_NAME, "密码错误")
                return
        self.doc, self.pdf_bytes, self.pdf_path, self.pdf_password = doc, data, path, password
        self.boxes, self.selected = {}, set()
        self._spans = {}
        self.undo_stack, self.redo_stack = [], []
        self.dirty = False
        self.page_no = 0
        self.fit_width = True
        self.lbl_pages.config(text=f"/ {doc.page_count}")
        self._update_title()
        self.render_page()

    def save_pdf(self):
        if not self.doc:
            return
        total = sum(len(v) for v in self.boxes.values())
        if total == 0:
            if not messagebox.askyesno(APP_NAME, "还没有任何码, 仍然保存吗?"):
                return
        base, _ = os.path.splitext(self.pdf_path)
        out = filedialog.asksaveasfilename(
            title="保存打码后的 PDF", defaultextension=".pdf",
            initialdir=os.path.dirname(self.pdf_path),
            initialfile=os.path.basename(base) + "_打码.pdf",
            filetypes=[("PDF 文件", "*.pdf")])
        if not out:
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
        self.dirty = False
        self._update_title()
        messagebox.showinfo(APP_NAME, f"已保存 ({total} 处打码):\n{out}")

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
