#!/usr/bin/env python3
"""
Spotify URL Finder — FLAC 분석 결과 JSON에서 문제 파일의 Spotify URL을 자동 검색
독립 실행형 GUI 프로그램
"""
import json
import os
import re
import sys
import threading
import webbrowser
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

# ═══════════════════════════════════════════════════════════════════════════════
# 색상 테마
# ═══════════════════════════════════════════════════════════════════════════════
_C = {
    "bg":        "#1a1a2e",
    "bg_card":   "#16213e",
    "bg_entry":  "#0f3460",
    "fg":        "#e6e6e6",
    "fg_dim":    "#8888aa",
    "accent":    "#1DB954",   # Spotify green
    "accent_h":  "#1ed760",
    "warn":      "#e94560",
    "orange":    "#f39c12",
    "blue":      "#3498db",
}

SPOTIFY_DASHBOARD_URL = "https://developer.spotify.com/dashboard"
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".spotify_config.json")


# ═══════════════════════════════════════════════════════════════════════════════
# 텍스트 정리 유틸리티
# ═══════════════════════════════════════════════════════════════════════════════
def _clean_text(s: str) -> str:
    """검색을 방해하는 괄호/특수문자/부제 제거"""
    # (xxx), [xxx], 【xxx】 제거
    s = re.sub(r"[\(\[【].*?[\)\]】]", "", s)
    # feat., ft., prod. 이후 제거
    s = re.sub(r"(?i)\s*(feat\.?|ft\.?|prod\.?).*", "", s)
    # 특수문자 제거 (한/영/일/숫자/공백만 남김)
    s = re.sub(r"[^\w\s\u3000-\u9fff\uac00-\ud7af]", " ", s)
    # 연속 공백 정리
    return re.sub(r"\s+", " ", s).strip()


def _romanize_artist(artist: str) -> str:
    """아티스트명 변형: 대표적인 일본 아티스트 로마자/원어 매핑"""
    # 기본적으로 그대로 반환 (API가 로마자/한자 모두 검색 가능)
    return artist.strip()


# ═══════════════════════════════════════════════════════════════════════════════
# 다단계 Spotify 검색
# ═══════════════════════════════════════════════════════════════════════════════
def _try_search(sp, query: str, market: str = "KR") -> dict | None:
    """단일 검색 시도, 결과 있으면 트랙 dict 반환"""
    try:
        result = sp.search(q=query, type="track", limit=1, market=market)
        items = result.get("tracks", {}).get("items", [])
        return items[0] if items else None
    except Exception:
        return None


def search_spotify(client_id: str, client_secret: str, tracks: list,
                   progress_cb=None) -> dict:
    """
    다단계 검색 알고리즘으로 매칭률을 극대화합니다.
    
    단계 1: track:"제목" artist:"아티스트" (정확 매칭)
    단계 2: "제목 아티스트" (자유 검색)
    단계 3: track:"정리된 제목" artist:"아티스트" (괄호/특수문자 제거)
    단계 4: "정리된 제목" (제목만)
    단계 5: market=None으로 글로벌 검색
    """
    try:
        import spotipy
        from spotipy.oauth2 import SpotifyClientCredentials
    except ImportError:
        return {"error": "spotipy 미설치.\n\npip install spotipy 를 실행하세요"}

    try:
        sp = spotipy.Spotify(auth_manager=SpotifyClientCredentials(
            client_id=client_id, client_secret=client_secret
        ))
        # 연결 테스트
        sp.search(q="test", type="track", limit=1)
    except Exception as e:
        return {"error": f"Spotify 인증 실패:\n{e}\n\nClient ID/Secret을 확인하세요"}

    matched, unmatched = [], []
    total = len(tracks)

    for i, t in enumerate(tracks):
        artist = t.get("artist", "")
        title = t.get("title", "")
        clean_title = _clean_text(title)
        clean_artist = _clean_text(artist)
        found = None

        # 단계 1: 정확한 field 검색
        if title and artist:
            q = f'track:"{title}" artist:"{artist}"'
            found = _try_search(sp, q)

        # 단계 2: 자유 검색 (제목 + 아티스트)
        if not found and title and artist:
            q = f"{title} {artist}"
            found = _try_search(sp, q)

        # 단계 3: 정리된 텍스트로 field 검색
        if not found and clean_title and clean_artist:
            q = f'track:"{clean_title}" artist:"{clean_artist}"'
            found = _try_search(sp, q)

        # 단계 4: 정리된 제목만으로 검색
        if not found and clean_title:
            q = f'track:"{clean_title}"'
            found = _try_search(sp, q)

        # 단계 5: 글로벌 마켓으로 자유 검색
        if not found:
            q = f"{clean_title} {clean_artist}".strip() or title or t.get("file_name", "")
            found = _try_search(sp, q, market=None)

        # 단계 6: 제목 단어 축소 (긴 제목의 앞 2~3 단어만)
        if not found and clean_title:
            words = clean_title.split()
            if len(words) > 2:
                short = " ".join(words[:3])
                found = _try_search(sp, short, market=None)

        if found:
            entry = {
                **t,
                "spotify_url": found["external_urls"].get("spotify", ""),
                "spotify_track": found["name"],
                "spotify_artist": ", ".join(a["name"] for a in found["artists"]),
                "spotify_album": found["album"]["name"],
            }
            matched.append(entry)
        else:
            unmatched.append({**t, "spotify_url": None, "reason": "트랙을 찾을 수 없음"})

        if progress_cb:
            progress_cb(i + 1, total)

    return {"matched": matched, "unmatched": unmatched}


# ═══════════════════════════════════════════════════════════════════════════════
# GUI
# ═══════════════════════════════════════════════════════════════════════════════
class SpotifyFinderGUI:
    def __init__(self):
        # 이미 Tk 루트가 있으면 Toplevel, 없으면 Tk 생성 (단일 EXE 빌드 호환)
        try:
            existing = tk._default_root
            if existing and existing.winfo_exists():
                self.root = tk.Toplevel()
            else:
                self.root = tk.Tk()
        except Exception:
            self.root = tk.Tk()
        self.root.title("🎵 Spotify URL Finder")
        self.root.geometry("960x750")
        self.root.configure(bg=_C["bg"])
        self.root.minsize(800, 650)

        self.problem_files = []
        self.result_data = None
        # 기본 다운로드 경로
        self.download_dir = tk.StringVar(value=os.path.join(os.path.expanduser("~"), "Desktop", "SpotiFLAC_Downloads"))

        self._build_ui()
        self._load_config()

    # ── 설정 저장/로드 ──
    def _load_config(self):
        """저장된 Client ID/Secret 불러오기"""
        try:
            if os.path.exists(CONFIG_PATH):
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                self.client_id.set(cfg.get("client_id", ""))
                self.client_secret.set(cfg.get("client_secret", ""))
        except Exception:
            pass

    def _save_config(self):
        """Client ID/Secret 저장"""
        try:
            cfg = {
                "client_id": self.client_id.get().strip(),
                "client_secret": self.client_secret.get().strip(),
            }
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
        except Exception:
            pass

    # ── UI 구성 ──
    def _build_ui(self):
        # 상단: 파일 선택 + Spotify 설정
        top = tk.Frame(self.root, bg=_C["bg_card"], pady=15, padx=20)
        top.pack(fill="x", padx=15, pady=(15, 5))

        # 제목 행
        title_frame = tk.Frame(top, bg=_C["bg_card"])
        title_frame.pack(fill="x")
        tk.Label(title_frame, text="🎵 Spotify URL Finder", font=("Segoe UI", 18, "bold"),
                 bg=_C["bg_card"], fg=_C["fg"]).pack(side="left")
        # Developer Dashboard 바로가기 버튼
        dash_btn = tk.Button(title_frame, text="🔑 API 키 발급받기",
                             font=("Segoe UI", 9),
                             bg=_C["accent"], fg="white",
                             activebackground=_C["accent_h"],
                             relief="flat", cursor="hand2", padx=12, pady=2,
                             command=lambda: webbrowser.open(SPOTIFY_DASHBOARD_URL))
        dash_btn.pack(side="right")

        tk.Label(top, text="FLAC 분석 결과에서 문제 파일의 Spotify 공유 URL을 자동으로 검색합니다",
                 font=("Segoe UI", 9), bg=_C["bg_card"], fg=_C["fg_dim"]).pack(anchor="w", pady=(2, 12))

        # JSON 파일 선택
        json_frame = tk.Frame(top, bg=_C["bg_card"])
        json_frame.pack(fill="x", pady=(0, 8))
        tk.Label(json_frame, text="분석 결과 JSON:", font=("Segoe UI", 10),
                 bg=_C["bg_card"], fg=_C["fg"]).pack(side="left")
        self.json_path = tk.StringVar()
        tk.Entry(json_frame, textvariable=self.json_path, font=("Consolas", 9), width=55,
                 bg=_C["bg_entry"], fg=_C["fg"], insertbackground="white",
                 relief="flat").pack(side="left", padx=(10, 5), ipady=4)
        tk.Button(json_frame, text="📂 찾기", font=("Segoe UI", 9),
                  bg=_C["bg_entry"], fg=_C["fg"], relief="flat", cursor="hand2",
                  command=self._browse_json).pack(side="left")

        # Spotify 자격증명
        cred_frame = tk.Frame(top, bg=_C["bg_card"])
        cred_frame.pack(fill="x", pady=(0, 8))

        tk.Label(cred_frame, text="Client ID:", font=("Segoe UI", 10),
                 bg=_C["bg_card"], fg=_C["fg"]).grid(row=0, column=0, sticky="w", pady=3)
        self.client_id = tk.StringVar()
        tk.Entry(cred_frame, textvariable=self.client_id, font=("Consolas", 9), width=40,
                 bg=_C["bg_entry"], fg=_C["fg"], insertbackground="white",
                 relief="flat").grid(row=0, column=1, padx=(10, 20), pady=3, ipady=4)

        tk.Label(cred_frame, text="Client Secret:", font=("Segoe UI", 10),
                 bg=_C["bg_card"], fg=_C["fg"]).grid(row=0, column=2, sticky="w", pady=3)
        self.client_secret = tk.StringVar()
        tk.Entry(cred_frame, textvariable=self.client_secret, font=("Consolas", 9), width=40,
                 show="*", bg=_C["bg_entry"], fg=_C["fg"], insertbackground="white",
                 relief="flat").grid(row=0, column=3, padx=(10, 0), pady=3, ipady=4)

        # 버튼 바
        btn_frame = tk.Frame(top, bg=_C["bg_card"])
        btn_frame.pack(fill="x")
        self.search_btn = tk.Button(btn_frame, text="🔍 Spotify 검색 시작", font=("Segoe UI", 11, "bold"),
                                    bg=_C["accent"], fg="white", activebackground=_C["accent_h"],
                                    relief="flat", cursor="hand2", pady=6,
                                    command=self._start_search)
        self.search_btn.pack(side="left")
        self.export_btn = tk.Button(btn_frame, text="💾 결과 저장 (JSON)", font=("Segoe UI", 10),
                                    bg=_C["bg_entry"], fg=_C["fg"], relief="flat", cursor="hand2",
                                    pady=6, state="disabled", command=self._export)
        self.export_btn.pack(side="left", padx=(10, 0))

        self.copy_all_btn = tk.Button(btn_frame, text="📋 클립보드 복사", font=("Segoe UI", 10),
                                      bg=_C["bg_entry"], fg=_C["fg"],
                                      relief="flat", cursor="hand2",
                                      pady=6, state="disabled", command=self._copy_all_tracks)
        self.copy_all_btn.pack(side="left", padx=(10, 0))

        self.add_to_pl_btn = tk.Button(btn_frame, text="🎵 SpotiFLAC 자동 다운로드", font=("Segoe UI", 10, "bold"),
                                       bg="#e91e63", fg="white",
                                       activebackground="#f06292",
                                       relief="flat", cursor="hand2",
                                       pady=6, state="disabled", command=self._auto_download_spotiflac)
        self.add_to_pl_btn.pack(side="left", padx=(10, 0))

        self.status_label = tk.Label(btn_frame, text="", font=("Segoe UI", 9),
                                     bg=_C["bg_card"], fg=_C["fg_dim"])
        self.status_label.pack(side="right")

        # 검색 프로그레스 바
        self.progress = ttk.Progressbar(self.root, mode="determinate")
        self.progress.pack(fill="x", padx=15, pady=(8, 2))

        # ── 다운로드 설정 영역 ──
        dl_frame = tk.Frame(self.root, bg=_C["bg_card"], padx=15, pady=10)
        dl_frame.pack(fill="x", padx=15, pady=(2, 2))

        # 다운로드 위치 선택
        dl_dir_row = tk.Frame(dl_frame, bg=_C["bg_card"])
        dl_dir_row.pack(fill="x")
        tk.Label(dl_dir_row, text="📁 다운로드 위치:", font=("Segoe UI", 9, "bold"),
                 bg=_C["bg_card"], fg=_C["fg"]).pack(side="left")
        tk.Entry(dl_dir_row, textvariable=self.download_dir, font=("Consolas", 9), width=55,
                 bg=_C["bg_entry"], fg=_C["fg"], insertbackground="white",
                 relief="flat").pack(side="left", padx=(8, 5), ipady=3)
        tk.Button(dl_dir_row, text="변경", font=("Segoe UI", 9),
                  bg=_C["bg_entry"], fg=_C["fg"], relief="flat", cursor="hand2",
                  command=self._browse_download_dir).pack(side="left")

        # 다운로드 전용 프로그레스바 + 상태
        dl_stat_row = tk.Frame(dl_frame, bg=_C["bg_card"])
        dl_stat_row.pack(fill="x", pady=(6, 0))
        self.dl_status_label = tk.Label(dl_stat_row, text="대기 중", font=("Segoe UI", 9),
                                        bg=_C["bg_card"], fg=_C["fg_dim"])
        self.dl_status_label.pack(side="left")
        self.dl_speed_label = tk.Label(dl_stat_row, text="", font=("Segoe UI", 9, "bold"),
                                       bg=_C["bg_card"], fg=_C["accent"])
        self.dl_speed_label.pack(side="right")
        self.dl_pct_label = tk.Label(dl_stat_row, text="", font=("Segoe UI", 9, "bold"),
                                     bg=_C["bg_card"], fg=_C["fg"])
        self.dl_pct_label.pack(side="right", padx=(0, 15))

        self.dl_progress = ttk.Progressbar(dl_frame, mode="determinate")
        self.dl_progress.pack(fill="x", pady=(4, 0))

        # 중간: 문제 파일 목록 표시
        mid = tk.Frame(self.root, bg=_C["bg"])
        mid.pack(fill="both", expand=True, padx=15, pady=(5, 15))

        # Treeview: 결과 테이블
        cols = ("status", "title", "artist", "spotify_url", "spotify_match")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", height=20)
        self.tree.heading("status", text="상태")
        self.tree.heading("title", text="제목")
        self.tree.heading("artist", text="아티스트")
        self.tree.heading("spotify_url", text="Spotify URL")
        self.tree.heading("spotify_match", text="Spotify 매칭")

        self.tree.column("status", width=90, anchor="center")
        self.tree.column("title", width=250)
        self.tree.column("artist", width=180)
        self.tree.column("spotify_url", width=250)
        self.tree.column("spotify_match", width=150)

        # 스크롤바
        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        # 스타일
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview",
                         background=_C["bg_card"], foreground=_C["fg"],
                         fieldbackground=_C["bg_card"], rowheight=28,
                         font=("Segoe UI", 9))
        style.configure("Treeview.Heading",
                         background=_C["bg_entry"], foreground=_C["fg"],
                         font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", _C["accent"])])
        style.configure("TProgressbar", troughcolor=_C["bg_card"],
                         background=_C["accent"], thickness=8)

        # URL 클릭 복사
        self.tree.bind("<Double-1>", self._on_double_click)

    # ── 다운로드 위치 변경 ──
    def _browse_download_dir(self):
        path = filedialog.askdirectory(
            title="다운로드 위치 선택",
            initialdir=self.download_dir.get()
        )
        if path:
            self.download_dir.set(path)

    # ── JSON 파일 찾기 ──
    def _browse_json(self):
        path = filedialog.askopenfilename(
            title="분석 결과 JSON 선택",
            filetypes=[("JSON", "*.json"), ("모든 파일", "*.*")],
            initialdir=os.path.dirname(os.path.abspath(__file__))
        )
        if path:
            self.json_path.set(path)
            self._load_json(path)

    def _load_json(self, path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            messagebox.showerror("오류", f"JSON 읽기 실패:\n{e}")
            return

        files = data.get("files", [])
        self.problem_files = []

        for item in files:
            status = item.get("status", "")
            if status in ("upscaled", "suspicious", "invalid"):
                # 파일명에서 제목/아티스트 추출
                fname = os.path.splitext(item.get("file_name", ""))[0]
                if " - " in fname:
                    parts = fname.split(" - ", 1)
                    title = parts[0].strip()
                    artist = parts[1].strip()
                else:
                    title = fname
                    artist = ""

                # JSON에 artist/title 태그가 있으면 우선 사용
                if item.get("artist"):
                    artist = item["artist"]
                if item.get("title"):
                    title = item["title"]

                self.problem_files.append({
                    "file_name": item.get("file_name", ""),
                    "file_path": item.get("file_path", ""),
                    "status": status,
                    "status_reason": item.get("status_reason", ""),
                    "title": title,
                    "artist": artist,
                })

        # Treeview 표시
        self.tree.delete(*self.tree.get_children())
        for pf in self.problem_files:
            status_emoji = {"upscaled": "❌", "suspicious": "⚠️", "invalid": "🚫"}.get(pf["status"], "?")
            self.tree.insert("", "end", values=(
                f"{status_emoji} {pf['status']}",
                pf["title"],
                pf["artist"],
                "검색 대기...",
                ""
            ))

        total = len(files)
        prob = len(self.problem_files)
        self.status_label.configure(
            text=f"총 {total}개 파일 중 문제 파일 {prob}개 발견",
            fg=_C["orange"] if prob > 0 else _C["accent"]
        )

    # ── Spotify 검색 ──
    def _start_search(self):
        if not self.problem_files:
            messagebox.showwarning("경고", "먼저 분석 결과 JSON을 로드하세요")
            return

        cid = self.client_id.get().strip()
        csecret = self.client_secret.get().strip()
        if not cid or not csecret:
            if messagebox.askyesno("Spotify API 키 필요",
                "Client ID와 Client Secret이 필요합니다.\n\n"
                "Spotify Developer Dashboard에서 발급받으시겠습니까?"):
                webbrowser.open(SPOTIFY_DASHBOARD_URL)
            return

        # 기존 결과 JSON이 있으면 덮어쓸지 확인
        auto_save_path = os.path.join(self.download_dir.get(), "spotify_problem_tracks.json")
        if os.path.exists(auto_save_path):
            if not messagebox.askyesno(
                "기존 파일 발견",
                f"다운로드 폴더에 이미 검색 결과 파일이 있습니다:\n{auto_save_path}\n\n덮어쓰시겠습니까?"
            ):
                return

        self.search_btn.configure(state="disabled", text="🔄 검색 중...")
        self.export_btn.configure(state="disabled")
        self.progress["value"] = 0
        self.progress["maximum"] = len(self.problem_files)

        # 자격증명 저장
        self._save_config()

        def worker():
            def on_progress(cur, total):
                self.root.after(0, lambda c=cur, t=total: [
                    self.progress.configure(value=c),
                    self.status_label.configure(text=f"검색 중... {c}/{t}")
                ])

            result = search_spotify(cid, csecret, self.problem_files, on_progress)
            self.root.after(0, lambda: self._on_search_done(result))

        threading.Thread(target=worker, daemon=True).start()

    def _on_search_done(self, result):
        self.search_btn.configure(state="normal", text="🔍 Spotify 검색 시작")

        if "error" in result:
            messagebox.showerror("오류", result["error"])
            return

        self.result_data = result
        matched = result.get("matched", [])
        unmatched = result.get("unmatched", [])

        # Treeview 업데이트
        self.tree.delete(*self.tree.get_children())

        for m in matched:
            status_emoji = {"upscaled": "❌", "suspicious": "⚠️", "invalid": "🚫"}.get(m.get("status", ""), "?")
            self.tree.insert("", "end", values=(
                f"{status_emoji} {m.get('status', '')}",
                m.get("title", ""),
                m.get("artist", ""),
                m.get("spotify_url", ""),
                f"✅ {m.get('spotify_artist', '')} - {m.get('spotify_track', '')}"
            ), tags=("matched",))

        for u in unmatched:
            status_emoji = {"upscaled": "❌", "suspicious": "⚠️", "invalid": "🚫"}.get(u.get("status", ""), "?")
            self.tree.insert("", "end", values=(
                f"{status_emoji} {u.get('status', '')}",
                u.get("title", ""),
                u.get("artist", ""),
                "—",
                f"❌ {u.get('reason', '못 찾음')}"
            ), tags=("unmatched",))

        self.tree.tag_configure("matched", foreground=_C["accent"])
        self.tree.tag_configure("unmatched", foreground=_C["warn"])

        self.export_btn.configure(state="normal")
        if matched:
            self.copy_all_btn.configure(state="normal")
            self.add_to_pl_btn.configure(state="normal")
        self.status_label.configure(
            text=f"✅ 완료! 매칭: {len(matched)}개 / 실패: {len(unmatched)}개",
            fg=_C["accent"]
        )

        # 자동 JSON 저장 (다운로드 폴더에)
        self._auto_save_json()

    # ── 자동 JSON 저장 (다운로드 폴더) ──
    def _auto_save_json(self):
        """검색 완료 후 다운로드 폴더에 자동으로 결과 JSON 저장"""
        if not self.result_data:
            return
        try:
            download_dir = self.download_dir.get()
            os.makedirs(download_dir, exist_ok=True)
            save_path = os.path.join(download_dir, "spotify_problem_tracks.json")
            output = {
                "summary": {
                    "total_problem_files": len(self.problem_files),
                    "spotify_matched": len(self.result_data.get("matched", [])),
                    "spotify_unmatched": len(self.result_data.get("unmatched", [])),
                },
                "matched": self.result_data.get("matched", []),
                "unmatched": self.result_data.get("unmatched", []),
            }
            with open(save_path, "w", encoding="utf-8") as f:
                json.dump(output, f, ensure_ascii=False, indent=2)
            self.status_label.configure(
                text=f"✅ 매칭 완료 & 자동 저장됨: {os.path.basename(save_path)}",
                fg=_C["accent"]
            )
        except Exception as e:
            print(f"자동 저장 오류: {e}")

    # ── URL 더블클릭 → 클립보드 복사 ──
    def _on_double_click(self, event):
        sel = self.tree.selection()
        if not sel:
            return
        values = self.tree.item(sel[0], "values")
        url = values[3] if len(values) > 3 else ""
        if url and url.startswith("http"):
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            self.status_label.configure(text=f"📋 URL 복사됨: {url}", fg=_C["blue"])

    # ── 결과 JSON 저장 ──
    def _export(self):
        if not self.result_data:
            return
        path = filedialog.asksaveasfilename(
            title="Spotify URL 결과 저장",
            defaultextension=".json",
            filetypes=[("JSON", "*.json")],
            initialfile="spotify_problem_tracks.json"
        )
        if not path:
            return

        output = {
            "summary": {
                "total_problem_files": len(self.problem_files),
                "spotify_matched": len(self.result_data.get("matched", [])),
                "spotify_unmatched": len(self.result_data.get("unmatched", [])),
            },
            "matched": self.result_data.get("matched", []),
            "unmatched": self.result_data.get("unmatched", []),
        }

        with open(path, "w", encoding="utf-8") as f:
            json.dump(output, f, ensure_ascii=False, indent=2)

        self.status_label.configure(text=f"💾 저장 완료: {os.path.basename(path)}", fg=_C["accent"])
        messagebox.showinfo("저장 완료", f"결과가 저장되었습니다:\n{path}")

    # ── 전체 트랙 복사 (대체 기능) ──
    def _copy_all_tracks(self):
        if not self.result_data or not self.result_data.get("matched"):
            messagebox.showwarning("경고", "먼저 Spotify 검색을 완료하세요")
            return

        matched = self.result_data["matched"]
        track_uris = []
        for m in matched:
            url = m.get("spotify_url", "")
            if url:
                track_uris.append(url)

        if not track_uris:
            messagebox.showwarning("경고", "복사할 트랙이 없습니다")
            return

        text_to_copy = "\n".join(track_uris)
        self.root.clipboard_clear()
        self.root.clipboard_append(text_to_copy)
        
        self.status_label.configure(text=f"📋 {len(track_uris)}곡 주소 복사 완료!", fg=_C["blue"])
        messagebox.showinfo(
            "클립보드 복사 완료",
            f"✅ {len(track_uris)}곡의 Spotify URL이 복사되었습니다!\n\n"
            "PC버전 Spotify 앱을 열고 새 플레이리스트를 만든 뒤,\n"
            "'Ctrl + V' (붙여넣기)를 하시면 모든 곡이 한 번에 추가됩니다!"
        )

    # ── SpotiFLAC 자동 다운로드 연동 ──
    def _auto_download_spotiflac(self):
        if not self.result_data or not self.result_data.get("matched"):
            messagebox.showwarning("경고", "먼저 Spotify 검색을 완료하세요")
            return

        matched = self.result_data["matched"]
        track_uris = []
        for m in matched:
            url = m.get("spotify_url", "")
            if url:
                track_uris.append(url)

        if not track_uris:
            messagebox.showwarning("경고", "추가할 트랙이 없습니다")
            return

        # 1. 상태 업데이트
        self.status_label.configure(text="⏳ SpotiFLAC API 연동 준비 중...", fg=_C["orange"])
        self.add_to_pl_btn.configure(state="disabled", text="🔄 API 전송 중...")
        self.root.update()

        def api_worker():
            import urllib.request
            import urllib.error
            import json
            import time

            total = len(matched)
            success_count = 0
            failed_tracks = []
            
            try:
                # --- Session Token 1회 발급 (루프 외부) ---
                self.root.after(0, lambda: self.status_label.configure(
                    text="� Session Token 1회 발급 중... (약 5초 소요)", fg=_C["blue"]
                ))
                token_cmd = [
                    os.path.join(os.path.expanduser("~"), ".spotidownloader", "get_token.exe"),
                    "--timeout", "5", "--retry", "1"
                ]
                import subprocess
                token_result = subprocess.run(
                    token_cmd, capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW
                )
                if token_result.returncode != 0 or not token_result.stdout.strip().startswith("eyJ"):
                    raise Exception(f"토큰 발급 실패: {token_result.stderr or token_result.stdout}")
                
                session_token = token_result.stdout.strip()
                # ------------------------------------------

                # 다운로드 폴더 설정
                download_dir = self.download_dir.get()
                os.makedirs(download_dir, exist_ok=True)

                # 전체 프로그레스바 초기화
                self.root.after(0, lambda: [
                    self.dl_progress.configure(maximum=total, value=0),
                    self.dl_status_label.configure(text=f"0/{total} 곡", fg=_C["fg"]),
                    self.dl_pct_label.configure(text="0%"),
                    self.dl_speed_label.configure(text="")
                ])

                for i, m in enumerate(matched):
                    url = m.get("spotify_url", "")
                    if not url:
                        continue
                        
                    # Spotify ID 추출
                    spotify_id = url.split("/")[-1].split("?")[0]
                    track_label = f"{m.get('spotify_artist', '?')} - {m.get('spotify_track', '?')}"
                    
                    payload = {"id": spotify_id}
                    
                    try:
                        # 2. Download Link 획득
                        self.root.after(0, lambda idx=i, lbl=track_label: [
                            self.status_label.configure(
                                text=f"📡 링크 요청 중... ({idx+1}/{total})", fg=_C["orange"]
                            ),
                            self.dl_status_label.configure(
                                text=f"({idx+1}/{total}) {lbl[:35]}", fg=_C["orange"]
                            )
                        ])
                        req = urllib.request.Request(
                            'https://api.spotidownloader.com/download',
                            data=json.dumps(payload).encode('utf-8'),
                            headers={
                                'Authorization': f'Bearer {session_token}',
                                'Content-Type': 'application/json',
                                'Origin': 'https://spotidownloader.com',
                                'Referer': 'https://spotidownloader.com/',
                                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36'
                            },
                            method='POST'
                        )
                        
                        with urllib.request.urlopen(req, timeout=30) as response:
                            if response.status != 200:
                                raise Exception(f"API HTTP 상태 에러: {response.status}")
                            data = json.loads(response.read().decode('utf-8'))
                            
                            if not data.get("success"):
                                raise Exception(f"API 응답 success=False (사유: {data.get('message', '알수없음')})")
                            
                            download_url = data.get("linkFlac") or data.get("link")
                            if not download_url:
                                raise Exception("다운로드 URL이 응답에 포함되지 않음")
                            
                            is_flac = bool(data.get("linkFlac"))
                            ext = ".flac" if is_flac else ".mp3"
                            
                        # 3. 파일 다운로드 (chunk 방식 + 속도/진행률 표시)
                        import re
                        safe_artist = re.sub(r'[\\/*?:"<>|]', "", m.get("spotify_artist", "Unknown"))
                        safe_track = re.sub(r'[\\/*?:"<>|]', "", m.get("spotify_track", "Unknown"))
                        filename = f"{safe_artist} - {safe_track}{ext}"
                        output_path = os.path.join(download_dir, filename)
                        
                        download_req = urllib.request.Request(
                            download_url,
                            headers={
                                'Authorization': f'Bearer {session_token}',
                                'Origin': 'https://spotidownloader.com',
                                'Referer': 'https://spotidownloader.com/',
                                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36'
                            },
                            method='GET'
                        )
                        
                        dl_start_time = time.time()
                        downloaded_bytes = 0
                        
                        with urllib.request.urlopen(download_req, timeout=300) as dl_resp:
                            content_length = dl_resp.headers.get('Content-Length')
                            file_size = int(content_length) if content_length else 0
                            
                            with open(output_path, 'wb') as f:
                                chunk_size = 65536  # 64KB chunks
                                while True:
                                    chunk = dl_resp.read(chunk_size)
                                    if not chunk:
                                        break
                                    f.write(chunk)
                                    downloaded_bytes += len(chunk)
                                    
                                    # 속도 계산
                                    elapsed = time.time() - dl_start_time
                                    speed = downloaded_bytes / elapsed if elapsed > 0 else 0
                                    if speed >= 1024 * 1024:
                                        speed_str = f"{speed / (1024*1024):.1f} MB/s"
                                    else:
                                        speed_str = f"{speed / 1024:.0f} KB/s"
                                    
                                    # 파일 진행률
                                    if file_size > 0:
                                        file_pct = downloaded_bytes / file_size * 100
                                        dl_mb = downloaded_bytes / (1024*1024)
                                        total_mb = file_size / (1024*1024)
                                        pct_text = f"{file_pct:.0f}% ({dl_mb:.1f}/{total_mb:.1f} MB)"
                                    else:
                                        dl_mb = downloaded_bytes / (1024*1024)
                                        pct_text = f"{dl_mb:.1f} MB"
                                    
                                    # 전체 곡 진행률
                                    overall_pct = ((i + (downloaded_bytes / file_size if file_size > 0 else 0.5)) / total) * 100
                                    
                                    self.root.after(0, lambda s=speed_str, p=pct_text, op=overall_pct, idx=i, lbl=track_label[:30]: [
                                        self.dl_speed_label.configure(text=s),
                                        self.dl_pct_label.configure(text=p),
                                        self.dl_status_label.configure(
                                            text=f"💾 ({idx+1}/{total}) {lbl}", fg=_C["accent"]
                                        ),
                                        self.dl_progress.configure(value=op * total / 100)
                                    ])
                        
                        success_count += 1
                        # 곡 완료 후 전체 프로그레스바 업데이트
                        self.root.after(0, lambda idx=i: [
                            self.dl_progress.configure(value=idx + 1),
                            self.dl_status_label.configure(
                                text=f"✅ ({idx+1}/{total}) 완료", fg=_C["accent"]
                            ),
                            self.dl_pct_label.configure(text=f"{(idx+1)/total*100:.0f}%"),
                            self.dl_speed_label.configure(text="")
                        ])
                        
                    except Exception as e:
                        err_str = str(e)
                        print(f"[{m.get('spotify_track', '')}] 개별 다운로드 에러: {err_str}")
                        failed_tracks.append({
                            "title": m.get("spotify_track", m.get("title", "")),
                            "artist": m.get("spotify_artist", m.get("artist", "")),
                            "spotify_url": m.get("spotify_url", ""),
                            "status": m.get("status", ""),
                            "error": err_str
                        })
                        self.root.after(0, lambda idx=i, err=err_str[:40]: [
                            self.dl_progress.configure(value=idx + 1),
                            self.dl_status_label.configure(
                                text=f"❌ ({idx+1}/{total}) 실패: {err}", fg=_C["warn"]
                            )
                        ])
                    
                    time.sleep(0.3)

                # 실패 곡이 있으면 download error.json 저장
                fail_count = len(failed_tracks)
                if failed_tracks:
                    try:
                        error_json_path = os.path.join(download_dir, "download error.json")
                        error_output = {
                            "summary": {
                                "total_attempted": total,
                                "success": success_count,
                                "failed": fail_count
                            },
                            "failed_tracks": failed_tracks
                        }
                        with open(error_json_path, "w", encoding="utf-8") as f:
                            json.dump(error_output, f, ensure_ascii=False, indent=2)
                    except Exception as je:
                        print(f"download error.json 저장 오류: {je}")

                final_dir = download_dir
                fail_list = failed_tracks  # lambda 캡처용

                def _show_dl_result():
                    self.add_to_pl_btn.configure(state="normal", text="🎵 SpotiFLAC 자동 다운로드")
                    self.dl_pct_label.configure(text="100%")
                    self.dl_speed_label.configure(text="")

                    if fail_list:
                        self.status_label.configure(
                            text=f"⚠️ 다운로드 완료: 성공 {success_count} / 실패 {len(fail_list)}", fg=_C["orange"]
                        )
                        self.dl_status_label.configure(
                            text=f"⚠️ {success_count}곡 성공, {len(fail_list)}곡 실패", fg=_C["orange"]
                        )
                        # 실패 목록 알림
                        fail_names = "\n".join(
                            f"  • {ft['artist']} - {ft['title']}" for ft in fail_list[:15]
                        )
                        if len(fail_list) > 15:
                            fail_names += f"\n  ... 외 {len(fail_list)-15}곡"
                        messagebox.showwarning(
                            "다운로드 일부 실패",
                            f"총 {total}곡 중 {len(fail_list)}곡 다운로드 실패:\n\n"
                            f"{fail_names}\n\n"
                            f"실패 목록이 저장되었습니다:\n{os.path.join(final_dir, 'download error.json')}"
                        )
                    else:
                        self.status_label.configure(
                            text=f"✅ 전체 다운로드 완료! ({success_count}/{total})", fg=_C["accent"]
                        )
                        self.dl_status_label.configure(
                            text=f"✅ 완료 ({success_count}/{total}곡)", fg=_C["accent"]
                        )
                        messagebox.showinfo(
                            "다운로드 완료",
                            f"✅ 총 {success_count}곡을 다운로드했습니다!\n\n저장 위치: {final_dir}"
                        )

                self.root.after(0, _show_dl_result)

            except Exception as e:
                err_msg = str(e)
                self.root.after(0, lambda: [
                    self.add_to_pl_btn.configure(state="normal", text="🎵 SpotiFLAC 자동 다운로드"),
                    self.status_label.configure(text="❌ API 전송 실패", fg=_C["warn"]),
                    self.dl_status_label.configure(text="❌ 실패", fg=_C["warn"]),
                    messagebox.showwarning(
                        "API 연동 실패", 
                        f"SpotiFLAC 백그라운드 서버와 통신 중 오류가 발생했습니다.\n서버가 켜져 있는지 확인해주세요.\n\n오류 내용:\n{err_msg}")
                ])

        import threading
        threading.Thread(target=api_worker, daemon=True).start()

    def run(self):
        self.root.mainloop()


# ═══════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    app = SpotifyFinderGUI()
    app.run()
