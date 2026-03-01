#!/usr/bin/env python3
"""
FLAC Quality Checker - 폴더 내 FLAC 파일의 진위 여부를 분석하는 도구

이 프로그램은 다음을 검사합니다:
1. 파일이 실제 FLAC 형식인지 (매직 바이트 확인)
2. 스펙트럼 분석을 통해 업스케일된 가짜 무손실인지 감지
3. 샘플 레이트, 비트 깊이 등 메타데이터 검증
"""

import os
import sys
import struct
import argparse
from pathlib import Path
from typing import Optional, Tuple, List, Dict
from dataclasses import dataclass
from enum import Enum
import json

try:
    import mutagen
    from mutagen.flac import FLAC
    HAS_MUTAGEN = True
except ImportError:
    HAS_MUTAGEN = False
    print("⚠️  mutagen 라이브러리가 없습니다. 'pip install mutagen'으로 설치하세요.")

try:
    import numpy as np
    from scipy.io import wavfile
    from scipy.fft import rfft, rfftfreq
    import soundfile as sf
    HAS_AUDIO_LIBS = True
except ImportError:
    HAS_AUDIO_LIBS = False


class VerificationStatus(Enum):
    GENUINE = "genuine"      # 진짜 무손실
    UPSCALED = "upscaled"    # 업스케일된 가짜
    SUSPICIOUS = "suspicious" # 의심스러움
    INVALID = "invalid"       # 유효하지 않은 FLAC
    ERROR = "error"           # 분석 오류


@dataclass
class FlacAnalysisResult:
    """FLAC 파일 분석 결과"""
    file_path: str
    file_name: str
    file_size: int
    is_valid_flac: bool
    sample_rate: Optional[int] = None
    bit_depth: Optional[int] = None
    channels: Optional[int] = None
    duration: Optional[float] = None
    bitrate: Optional[int] = None
    
    # 태그 정보
    artist: Optional[str] = None
    title: Optional[str] = None
    album: Optional[str] = None
    
    # 스펙트럼 분석 결과
    max_frequency: Optional[float] = None
    frequency_cutoff: Optional[float] = None
    spectrum_quality_score: Optional[float] = None
    
    # 오디오 메트릭 (SpotiFLAC 호환)
    peak_amplitude: Optional[float] = None   # 최대 진폭 (dB)
    rms_level: Optional[float] = None         # RMS 에너지 레벨 (dB)
    dynamic_range: Optional[float] = None     # 다이나믹 레인지 (dB) = Peak - RMS
    
    # 최종 판정
    status: VerificationStatus = VerificationStatus.ERROR
    status_reason: str = ""
    
    def to_dict(self) -> dict:
        return {
            "file_path": self.file_path,
            "file_name": self.file_name,
            "file_size": self.file_size,
            "is_valid_flac": self.is_valid_flac,
            "artist": self.artist,
            "title": self.title,
            "album": self.album,
            "sample_rate": self.sample_rate,
            "bit_depth": self.bit_depth,
            "channels": self.channels,
            "duration": round(self.duration, 2) if self.duration else None,
            "bitrate": self.bitrate,
            "max_frequency": round(self.max_frequency, 2) if self.max_frequency else None,
            "frequency_cutoff": round(self.frequency_cutoff, 2) if self.frequency_cutoff else None,
            "spectrum_quality_score": round(self.spectrum_quality_score, 2) if self.spectrum_quality_score else None,
            "peak_amplitude": round(self.peak_amplitude, 2) if self.peak_amplitude is not None else None,
            "rms_level": round(self.rms_level, 2) if self.rms_level is not None else None,
            "dynamic_range": round(self.dynamic_range, 2) if self.dynamic_range is not None else None,
            "status": self.status.value,
            "status_reason": self.status_reason
        }


def check_flac_magic_bytes(file_path: str) -> bool:
    """FLAC 파일의 매직 바이트(fLaC)를 확인합니다."""
    try:
        with open(file_path, 'rb') as f:
            magic = f.read(4)
            return magic == b'fLaC'
    except Exception:
        return False


def get_flac_metadata(file_path: str) -> Optional[Dict]:
    """FLAC 파일의 메타데이터와 태그를 읽습니다."""
    if not HAS_MUTAGEN:
        return None
    
    try:
        audio = FLAC(file_path)
        return {
            "sample_rate": audio.info.sample_rate,
            "bit_depth": audio.info.bits_per_sample,
            "channels": audio.info.channels,
            "duration": audio.info.length,
            "bitrate": audio.info.bitrate,
            # 태그 정보 (Vorbis Comment)
            "artist": audio.get("artist", [""])[0],
            "title": audio.get("title", [""])[0],
            "album": audio.get("album", [""])[0],
        }
    except Exception as e:
        return None


def analyze_audio_fast(file_path: str, sample_rate: int) -> dict:
    """
    스펙트럼 분석 + 오디오 메트릭을 한 번의 파일 읽기로 수행합니다.
    SpotiFLAC의 time-slice 방식 FFT + calculateRealAudioMetrics를 통합.
    
    Returns:
        dict with keys: max_frequency, frequency_cutoff, quality_score,
                        peak_amplitude, rms_level, dynamic_range
    """
    empty = {
        "max_frequency": None, "frequency_cutoff": None, "quality_score": None,
        "peak_amplitude": None, "rms_level": None, "dynamic_range": None,
    }
    
    if not HAS_AUDIO_LIBS:
        return empty
    
    try:
        import math
        
        # ── 파일 정보 (디코딩 없이 메타데이터만) ──
        info = sf.info(file_path)
        total_frames = info.frames
        sr = info.samplerate
        
        import random
        seg_len = sr * 10  # 구간당 10초
        
        # ── 4구간(앞/중간/끝/랜덤) 시작 위치 결정 ──
        if total_frames <= seg_len:
            segments = [(0, total_frames)]
        elif total_frames <= seg_len * 2:
            segments = [(0, seg_len), (total_frames - seg_len, seg_len)]
        else:
            mid_start = (total_frames - seg_len) // 2
            end_start = total_frames - seg_len
            segments = [
                (0, seg_len),           # 앞 10초
                (mid_start, seg_len),   # 중간 10초
                (end_start, seg_len),   # 끝 10초
            ]
            # 랜덤 4번째 구간 (기존 구간과 겹치지 않는 위치)
            if total_frames >= seg_len * 4:
                used = {0, mid_start, end_start}
                for _ in range(20):  # 최대 20번 시도
                    rnd = random.randint(seg_len, total_frames - seg_len * 2)
                    # 기존 구간과 seg_len 이상 떨어져 있는지 확인
                    if all(abs(rnd - u) >= seg_len for u in used):
                        segments.append((rnd, seg_len))  # 랜덤 10초
                        break
        
        # ── 파일 1회 오픈 + seek로 각 구간 읽기 (오버헤드 최소화) ──
        mono_segments = []
        with sf.SoundFile(file_path) as f:
            for start_frame, nframes in segments:
                f.seek(start_frame)
                data = f.read(nframes, dtype='float32', always_2d=True)
                if data.shape[1] > 1:
                    mono_segments.append(np.mean(data, axis=1))
                else:
                    mono_segments.append(data[:, 0])
        
        all_mono = np.concatenate(mono_segments)
        if len(all_mono) == 0:
            return empty
        
        # ══ 오디오 메트릭 (3구간 결합) ══
        abs_data = np.abs(all_mono)
        peak = float(np.max(abs_data))
        if peak <= 0:
            return empty
        peak_db = 20.0 * math.log10(peak)
        
        rms = float(np.sqrt(np.mean(all_mono ** 2)))
        rms_db = 20.0 * math.log10(rms) if rms > 0 else -120.0
        dynamic_range = peak_db - rms_db
        
        # ══ 스펙트럼 — 각 구간에서 rfft 청크 → 전체 평균 ══
        FFT_SIZE = 8192
        hann = np.hanning(FFT_SIZE).astype(np.float32)
        half = FFT_SIZE // 2 + 1
        
        avg_spectrum = np.zeros(half, dtype=np.float64)
        total_chunks = 0
        
        for seg in mono_segments:
            seg_samples = len(seg)
            if seg_samples < FFT_SIZE:
                padded = np.zeros(FFT_SIZE, dtype=np.float32)
                padded[:seg_samples] = seg
                avg_spectrum += np.abs(rfft(padded * hann))
                total_chunks += 1
            else:
                n_ch = min(4, seg_samples // FFT_SIZE)
                if n_ch < 1:
                    n_ch = 1
                step = (seg_samples - FFT_SIZE) // max(1, n_ch - 1) if n_ch > 1 else 0
                for i in range(n_ch):
                    offset = i * step
                    chunk = seg[offset:offset + FFT_SIZE] * hann
                    avg_spectrum += np.abs(rfft(chunk))
                    total_chunks += 1
        
        if total_chunks > 0:
            avg_spectrum /= total_chunks
        
        # dB 변환 + 정규화
        frequencies = rfftfreq(FFT_SIZE, 1.0 / sr)
        fft_db = np.where(avg_spectrum > 1e-10, 20.0 * np.log10(avg_spectrum), -200.0)
        max_db = float(np.max(fft_db))
        fft_norm = fft_db - max_db
        
        # 최대 유효 주파수 (-60dB 이상)
        sig = np.where(fft_norm > -60.0)[0]
        max_frequency = float(frequencies[sig[-1]]) if len(sig) > 0 else 0.0
        
        # ══ 컷오프 주파수 감지 ══
        # 실측: 정상 FLAC → 에너지가 점진 감소, 나이퀴스트 근처에서만 자연 급락
        #        업스케일   → 중간 주파수(예: 16~18kHz)에서 절벽처럼 급락
        nyquist = sr / 2
        
        # 20개 대역으로 세분화하여 분석
        n_bands = 20
        band_size = max(1, len(fft_norm) // n_bands)
        band_energies = []
        band_freqs = []
        for b in range(n_bands):
            s = b * band_size
            e = min(s + band_size, len(fft_norm))
            band_energies.append(float(np.mean(fft_norm[s:e])))
            band_freqs.append(float(frequencies[min(s, half - 1)]))
        
        # 인접 대역 간 에너지 차이 계산
        band_diffs = []
        for b in range(1, len(band_energies)):
            band_diffs.append(band_energies[b - 1] - band_energies[b])
        
        # 컷오프 찾기: 나이퀴스트 90% 이전에 25dB 이상 급락이 있으면 컷오프
        # (나이퀴스트 근처의 자연 감쇠는 무시)
        nyquist_90_band = int(n_bands * 0.9)
        frequency_cutoff = float(nyquist)  # 기본값
        
        for b in range(len(band_diffs)):
            if b >= nyquist_90_band:
                break  # 나이퀴스트 90% 이후는 자연 감쇠로 간주
            if band_diffs[b] > 25.0:
                # 급격한 드롭 발견 → 이 지점이 컷오프
                frequency_cutoff = band_freqs[b + 1] if b + 1 < len(band_freqs) else float(nyquist)
                break
        
        # 급격한 드롭이 없어도, 고역대 에너지 수준으로 quality 계산
        # band 7-8 (상위 35-45%) 에너지가 -65dB 이하이면 컷오프 반영
        if frequency_cutoff >= nyquist and len(band_energies) >= 10:
            upper_mid = np.mean(band_energies[n_bands*7//10 : n_bands*9//10])
            if upper_mid < -65.0:
                # 고역대가 매우 약함 → 실효 컷오프 추정
                # -60dB 이상 에너지가 있는 마지막 대역 찾기
                for b in range(len(band_energies) - 1, -1, -1):
                    if band_energies[b] > -60.0:
                        frequency_cutoff = band_freqs[min(b + 1, len(band_freqs) - 1)]
                        break
        
        quality_score = (frequency_cutoff / nyquist) * 100.0 if nyquist > 0 else 0.0
        
        return {
            "max_frequency": max_frequency,
            "frequency_cutoff": frequency_cutoff,
            "quality_score": quality_score,
            "peak_amplitude": peak_db,
            "rms_level": rms_db,
            "dynamic_range": dynamic_range,
        }
        
    except Exception as e:
        print(f"    ⚠️  분석 오류: {e}")
        return empty


def determine_status(result: FlacAnalysisResult) -> Tuple[VerificationStatus, str]:
    """분석 결과를 바탕으로 최종 판정을 내립니다."""
    
    if not result.is_valid_flac:
        return VerificationStatus.INVALID, "유효한 FLAC 파일이 아닙니다"
    
    if result.sample_rate is None:
        return VerificationStatus.ERROR, "메타데이터를 읽을 수 없습니다"
    
    # 스펙트럼 분석 결과가 있는 경우
    if result.spectrum_quality_score is not None:
        # 분석 실패 (디코더 에러 등)
        if result.spectrum_quality_score < 0:
            return VerificationStatus.SUSPICIOUS, "스펙트럼 분석 실패 (파일 손상 또는 비표준 인코딩 의심)"
        
        nyquist = result.sample_rate / 2
        
        # 예상 주파수 컷오프 (CD 품질 = 22.05kHz, Hi-Res = 더 높음)
        expected_cutoff = nyquist * 0.9  # 나이퀴스트의 90% 이상이면 정상
        
        if result.frequency_cutoff and result.frequency_cutoff < 18000:
            # 컷오프가 18kHz 미만이면 업스케일 의심
            if result.sample_rate > 44100:
                return VerificationStatus.UPSCALED, f"하이레즈로 표시되나 실제 주파수 범위가 {result.frequency_cutoff/1000:.1f}kHz로 제한됨"
            else:
                return VerificationStatus.SUSPICIOUS, f"주파수 범위가 {result.frequency_cutoff/1000:.1f}kHz로 제한됨"
        
        if result.spectrum_quality_score >= 85:
            # Dynamic Range 보조 판정 (SpotiFLAC 호환)
            dr_note = ""
            if result.dynamic_range is not None:
                if result.dynamic_range < 4:
                    return VerificationStatus.SUSPICIOUS, f"스펙트럼은 양호하나 Dynamic Range가 매우 낮음 ({result.dynamic_range:.1f}dB) — 과도한 압축 의심"
                elif result.dynamic_range < 6:
                    dr_note = f" (DR {result.dynamic_range:.1f}dB — 다소 압축됨)"
            return VerificationStatus.GENUINE, f"스펙트럼 분석 결과 진정한 무손실 ({result.spectrum_quality_score:.0f}%){dr_note}"
        elif result.spectrum_quality_score >= 60:
            return VerificationStatus.SUSPICIOUS, f"스펙트럼 품질 점수가 낮음 ({result.spectrum_quality_score:.0f}%)"
        else:
            return VerificationStatus.UPSCALED, f"업스케일된 것으로 추정됨 (품질 점수: {result.spectrum_quality_score:.0f}%)"
    
    # 스펙트럼 분석 없이 메타데이터만으로 판단
    if result.bit_depth and result.bit_depth >= 16:
        if result.sample_rate >= 44100:
            return VerificationStatus.GENUINE, f"{result.bit_depth}bit/{result.sample_rate}Hz - 기본 검증 통과 (스펙트럼 분석 불가)"
    
    return VerificationStatus.SUSPICIOUS, "추가 분석 필요"


def analyze_flac_file(file_path: str, deep_analysis: bool = True) -> FlacAnalysisResult:
    """단일 FLAC 파일을 분석합니다."""
    
    file_path = os.path.abspath(file_path)
    file_name = os.path.basename(file_path)
    
    # 기본 결과 초기화
    result = FlacAnalysisResult(
        file_path=file_path,
        file_name=file_name,
        file_size=os.path.getsize(file_path) if os.path.exists(file_path) else 0,
        is_valid_flac=False
    )
    
    # 1. 매직 바이트 확인
    if not check_flac_magic_bytes(file_path):
        result.status = VerificationStatus.INVALID
        result.status_reason = "FLAC 매직 바이트(fLaC)가 없습니다"
        return result
    
    result.is_valid_flac = True
    
    # 2. 메타데이터 + 태그 읽기
    metadata = get_flac_metadata(file_path)
    if metadata:
        result.sample_rate = metadata["sample_rate"]
        result.bit_depth = metadata["bit_depth"]
        result.channels = metadata["channels"]
        result.duration = metadata["duration"]
        result.bitrate = metadata["bitrate"]
        result.artist = metadata.get("artist", "") or ""
        result.title = metadata.get("title", "") or ""
        result.album = metadata.get("album", "") or ""
    
    # 3. 심층 분석 (스펙트럼 + 오디오 메트릭 통합)
    if deep_analysis and HAS_AUDIO_LIBS and result.sample_rate:
        metrics = analyze_audio_fast(file_path, result.sample_rate)
        result.max_frequency = metrics["max_frequency"]
        result.frequency_cutoff = metrics["frequency_cutoff"]
        result.spectrum_quality_score = metrics["quality_score"]
        result.peak_amplitude = metrics["peak_amplitude"]
        result.rms_level = metrics["rms_level"]
        result.dynamic_range = metrics["dynamic_range"]
        
        # 심층 분석을 시도했으나 모든 결과가 None이면 → 분석 실패 마킹
        if all(v is None for v in [result.max_frequency, result.frequency_cutoff, result.spectrum_quality_score]):
            result.spectrum_quality_score = -1  # 명시적 분석 실패 표시
    
    # 4. 최종 판정
    result.status, result.status_reason = determine_status(result)
    
    return result


def scan_folder(folder_path: str, deep_analysis: bool = True, recursive: bool = True) -> List[FlacAnalysisResult]:
    """폴더 내 모든 FLAC 파일을 스캔합니다."""
    
    results = []
    folder_path = os.path.abspath(folder_path)
    
    if not os.path.isdir(folder_path):
        print(f"❌ 유효하지 않은 폴더 경로: {folder_path}")
        return results
    
    # FLAC 파일 찾기
    flac_files = []
    if recursive:
        for root, dirs, files in os.walk(folder_path):
            for file in files:
                if file.lower().endswith('.flac'):
                    flac_files.append(os.path.join(root, file))
    else:
        for file in os.listdir(folder_path):
            if file.lower().endswith('.flac'):
                flac_files.append(os.path.join(folder_path, file))
    
    total_files = len(flac_files)
    print(f"\n📂 폴더 스캔 완료: {folder_path}")
    print(f"📁 발견된 FLAC 파일: {total_files}개\n")
    
    if total_files == 0:
        print("⚠️  FLAC 파일을 찾을 수 없습니다.")
        return results
    
    print("=" * 80)
    
    for i, file_path in enumerate(flac_files, 1):
        print(f"\n[{i}/{total_files}] 분석 중: {os.path.basename(file_path)}")
        
        result = analyze_flac_file(file_path, deep_analysis)
        results.append(result)
        
        # 결과 출력
        status_emoji = {
            VerificationStatus.GENUINE: "✅",
            VerificationStatus.UPSCALED: "❌",
            VerificationStatus.SUSPICIOUS: "⚠️",
            VerificationStatus.INVALID: "🚫",
            VerificationStatus.ERROR: "❓"
        }
        
        emoji = status_emoji.get(result.status, "❓")
        
        if result.is_valid_flac:
            print(f"    📊 {result.sample_rate}Hz / {result.bit_depth}bit / {result.channels}ch")
            if result.duration:
                minutes = int(result.duration // 60)
                seconds = int(result.duration % 60)
                print(f"    ⏱️  길이: {minutes}:{seconds:02d}")
            if result.frequency_cutoff:
                print(f"    🎵 주파수 컷오프: {result.frequency_cutoff/1000:.1f}kHz")
            if result.spectrum_quality_score:
                print(f"    📈 품질 점수: {result.spectrum_quality_score:.0f}%")
            if result.dynamic_range is not None:
                print(f"    🔊 Peak: {result.peak_amplitude:.1f}dB / RMS: {result.rms_level:.1f}dB / DR: {result.dynamic_range:.1f}dB")
        
        print(f"    {emoji} 판정: {result.status.value.upper()} - {result.status_reason}")
    
    return results


def print_summary(results: List[FlacAnalysisResult]):
    """분석 결과 요약을 출력합니다."""
    
    if not results:
        return
    
    print("\n" + "=" * 80)
    print("📊 분석 결과 요약")
    print("=" * 80)
    
    total = len(results)
    genuine = sum(1 for r in results if r.status == VerificationStatus.GENUINE)
    upscaled = sum(1 for r in results if r.status == VerificationStatus.UPSCALED)
    suspicious = sum(1 for r in results if r.status == VerificationStatus.SUSPICIOUS)
    invalid = sum(1 for r in results if r.status == VerificationStatus.INVALID)
    errors = sum(1 for r in results if r.status == VerificationStatus.ERROR)
    
    print(f"\n총 파일 수: {total}")
    print(f"  ✅ 진짜 무손실 (Genuine): {genuine} ({genuine/total*100:.1f}%)")
    print(f"  ❌ 업스케일됨 (Upscaled): {upscaled} ({upscaled/total*100:.1f}%)")
    print(f"  ⚠️  의심스러움 (Suspicious): {suspicious} ({suspicious/total*100:.1f}%)")
    print(f"  🚫 유효하지 않음 (Invalid): {invalid} ({invalid/total*100:.1f}%)")
    print(f"  ❓ 오류 (Error): {errors} ({errors/total*100:.1f}%)")
    
    # 문제가 있는 파일 목록
    problem_files = [r for r in results if r.status in [VerificationStatus.UPSCALED, VerificationStatus.INVALID]]
    if problem_files:
        print(f"\n⚠️  문제가 발견된 파일들:")
        for r in problem_files:
            status_emoji = "❌" if r.status == VerificationStatus.UPSCALED else "🚫"
            print(f"  {status_emoji} {r.file_name}")
            print(f"      └── {r.status_reason}")


def export_results(results: List[FlacAnalysisResult], output_path: str):
    """분석 결과를 JSON 파일로 내보냅니다."""
    
    data = {
        "summary": {
            "total": len(results),
            "genuine": sum(1 for r in results if r.status == VerificationStatus.GENUINE),
            "upscaled": sum(1 for r in results if r.status == VerificationStatus.UPSCALED),
            "suspicious": sum(1 for r in results if r.status == VerificationStatus.SUSPICIOUS),
            "invalid": sum(1 for r in results if r.status == VerificationStatus.INVALID),
            "error": sum(1 for r in results if r.status == VerificationStatus.ERROR)
        },
        "files": [r.to_dict() for r in results]
    }
    
    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    
    print(f"\n💾 결과가 저장되었습니다: {output_path}")


def export_problem_files_with_spotify(
    results: List[FlacAnalysisResult],
    output_path: str
) -> dict:
    """
    문제 파일(업스케일/의심스러움/유효하지않음)을 필터링하고,
    로컬 SpotiFLAC API 서버(:49153)에서 검색하여 JSON을 생성합니다.

    Returns:
        dict: {"matched": [...], "unmatched": [...], "summary": {...}}
    """
    import urllib.request
    import urllib.error
    
    # 문제 파일 필터링
    problem_statuses = {VerificationStatus.UPSCALED, VerificationStatus.SUSPICIOUS, VerificationStatus.INVALID}
    problem_files = [r for r in results if r.status in problem_statuses]

    if not problem_files:
        print("✅ 문제 파일이 없습니다!")
        return {"matched": [], "unmatched": [], "summary": {"total": 0}}

    matched = []
    unmatched = []

    for i, r in enumerate(problem_files):
        artist = r.artist or ""
        title = r.title or ""

        if not artist and not title:
            name = os.path.splitext(r.file_name)[0]
            if " - " in name:
                parts = name.split(" - ", 1)
                title, artist = parts[0].strip(), parts[1].strip()
            else:
                title = name

        query_parts = []
        if artist:
            query_parts.append(artist)
        if title:
            query_parts.append(title)
        query = " ".join(query_parts) if query_parts else r.file_name

        try:
            payload = {"query": query, "limit": 1}
            req = urllib.request.Request(
                'http://localhost:49153/api/search',
                data=json.dumps(payload).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
                method='POST'
            )
            
            with urllib.request.urlopen(req, timeout=10) as response:
                if response.status == 200:
                    data = json.loads(response.read().decode('utf-8'))
                    tracks = data.get("results", [])
                else:
                    tracks = []

            if tracks:
                track = tracks[0]
                spotify_url = track.get("url", "")
                track_name = track.get("name", "")
                
                track_artist = ""
                if track.get("artists"):
                    track_artist = ", ".join(a.get("name", "") for a in track["artists"])
                    
                album_name = track.get("album", "")

                entry = {
                    "file_name": r.file_name,
                    "file_path": r.file_path,
                    "status": r.status.value,
                    "status_reason": r.status_reason,
                    "flac_artist": artist,
                    "flac_title": title,
                    "spotify_url": spotify_url,
                    "spotify_track": track_name,
                    "spotify_artist": track_artist,
                    "spotify_album": album_name,
                }
                matched.append(entry)
                print(f"  ✅ [{i+1}/{len(problem_files)}] {artist} - {title} → {spotify_url}")
            else:
                entry = {
                    "file_name": r.file_name,
                    "file_path": r.file_path,
                    "status": r.status.value,
                    "flac_artist": artist,
                    "flac_title": title,
                    "spotify_url": None,
                    "reason": "Spotify에서 트랙을 찾을 수 없음",
                }
                unmatched.append(entry)
                print(f"  ❌ [{i+1}/{len(problem_files)}] {artist} - {title} → 못 찾음")
        except Exception as e:
            unmatched.append({
                "file_name": r.file_name,
                "file_path": r.file_path,
                "status": r.status.value,
                "flac_artist": artist,
                "flac_title": title,
                "spotify_url": None,
                "reason": f"API 로드 오류: {str(e)}",
            })
            print(f"  ❌ [{i+1}/{len(problem_files)}] {artist} - {title} → 예외 발생")

    # JSON 저장
    output = {
        "summary": {
            "total_problem_files": len(problem_files),
            "spotify_matched": len(matched),
            "spotify_unmatched": len(unmatched),
        },
        "matched": matched,
        "unmatched": unmatched,
    }

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"\n💾 Spotify URL 목록 저장됨: {output_path}")
    print(f"   매칭 성공: {len(matched)}개 / 실패: {len(unmatched)}개")

    return output


def main_cli():
    """CLI 모드 엔트리포인트"""
    parser = argparse.ArgumentParser(
        description='FLAC Quality Checker - 폴더 내 FLAC 파일의 진위 여부를 분석합니다',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
예시:
  python flac_checker.py "C:\\Music\\Albums"
  python flac_checker.py "C:\\Music" --no-deep --no-recursive
  python flac_checker.py "C:\\Music" --output results.json
        """
    )
    
    parser.add_argument('folder', help='스캔할 폴더 경로')
    parser.add_argument('--no-deep', action='store_true', 
                        help='심층 스펙트럼 분석 비활성화 (더 빠르지만 정확도 낮음)')
    parser.add_argument('--no-recursive', action='store_true',
                        help='하위 폴더 스캔 비활성화')
    parser.add_argument('--output', '-o', type=str,
                        help='결과를 JSON 파일로 저장')
    
    args = parser.parse_args()
    
    print("\n" + "=" * 80)
    print("🎵 FLAC Quality Checker v1.0")
    print("   폴더 내 FLAC 파일의 진위 여부를 분석합니다")
    print("=" * 80)
    
    if not HAS_MUTAGEN:
        print("\n⚠️  필수 라이브러리 'mutagen'이 설치되지 않았습니다.")
        print("   pip install mutagen")
        sys.exit(1)
    
    if not HAS_AUDIO_LIBS:
        print("\n⚠️  심층 분석 라이브러리가 설치되지 않았습니다.")
        print("   심층 분석을 위해 다음을 설치하세요:")
        print("   pip install numpy scipy soundfile")
        print("\n   기본 검증만 수행합니다...")
    
    deep_analysis = not args.no_deep and HAS_AUDIO_LIBS
    recursive = not args.no_recursive
    
    # 폴더 스캔 및 분석
    results = scan_folder(args.folder, deep_analysis, recursive)
    
    # 요약 출력
    print_summary(results)
    
    # 결과 저장
    if args.output:
        export_results(results, args.output)
    
    print("\n✨ 분석 완료!")


# ═══════════════════════════════════════════════════════════════════════════════
# GUI 모드 — 인수 없이 실행 시 자동으로 GUI 실행
# ═══════════════════════════════════════════════════════════════════════════════

# tkinter 임포트 (GUI 모드에서만 사용)
import tkinter as tk
from tkinter import filedialog, ttk
import threading

try:
    import customtkinter as ctk
    HAS_CTK = True
except ImportError:
    HAS_CTK = False

# 컬러 테마
_COLORS = {
    "bg_dark": "#0f1923", "bg_sidebar": "#162231", "bg_card": "#1a2d42",
    "bg_input": "#1e3a5f", "bg_hover": "#243b55",
    "accent": "#00d4aa", "accent_hover": "#00f5c4",
    "text_primary": "#e8edf3", "text_secondary": "#8899aa", "text_muted": "#556677",
    "genuine": "#00e676", "upscaled": "#ff5252", "suspicious": "#ffab40",
    "invalid": "#78909c", "error": "#b0bec5", "border": "#2a4060",
    "progress_bg": "#1a2d42", "scrollbar": "#2a4060",
}

_STATUS_COLORS = {
    VerificationStatus.GENUINE: _COLORS["genuine"],
    VerificationStatus.UPSCALED: _COLORS["upscaled"],
    VerificationStatus.SUSPICIOUS: _COLORS["suspicious"],
    VerificationStatus.INVALID: _COLORS["invalid"],
    VerificationStatus.ERROR: _COLORS["error"],
}

_STATUS_LABELS = {
    VerificationStatus.GENUINE: "✅ 진짜 무손실",
    VerificationStatus.UPSCALED: "❌ 업스케일됨",
    VerificationStatus.SUSPICIOUS: "⚠️ 의심스러움",
    VerificationStatus.INVALID: "🚫 유효하지 않음",
    VerificationStatus.ERROR: "❓ 분석 오류",
}


class FlacCheckerGUI:
    """FLAC Quality Checker GUI — customtkinter 기반 모던 다크 테마"""

    def __init__(self):
        if HAS_CTK:
            ctk.set_appearance_mode("dark")
            ctk.set_default_color_theme("dark-blue")
            self.root = ctk.CTk()
        else:
            self.root = tk.Tk()

        self.root.title("🎵 FLAC Quality Checker")
        self.root.geometry("1200x800")
        self.root.minsize(900, 600)
        self.root.configure(bg=_COLORS["bg_dark"])

        self.results: List[FlacAnalysisResult] = []
        self.selected_folder = ""
        self.is_scanning = False
        self.deep_analysis_var = tk.BooleanVar(value=True)
        self.recursive_var = tk.BooleanVar(value=True)
        
        # 일시중지/정지 제어 이벤트
        self._pause_event = threading.Event()
        self._pause_event.set()  # 초기: 실행 상태
        self._stop_event = threading.Event()
        self._executor = None

        self._build_sidebar()
        self._build_main_area()
        self._configure_styles()

    # ── 사이드바 ──
    def _build_sidebar(self):
        sidebar = tk.Frame(self.root, bg=_COLORS["bg_sidebar"], width=300)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        self.root.grid_columnconfigure(1, weight=1)
        self.root.grid_rowconfigure(0, weight=1)

        # 타이틀
        tf = tk.Frame(sidebar, bg=_COLORS["bg_sidebar"])
        tf.pack(fill="x", padx=20, pady=(20, 5))
        tk.Label(tf, text="🎵 FLAC Checker", font=("Segoe UI", 18, "bold"),
                 fg=_COLORS["accent"], bg=_COLORS["bg_sidebar"]).pack(anchor="w")
        tk.Label(tf, text="무손실 오디오 품질 분석기", font=("Segoe UI", 10),
                 fg=_COLORS["text_secondary"], bg=_COLORS["bg_sidebar"]).pack(anchor="w", pady=(2, 0))

        tk.Frame(sidebar, bg=_COLORS["border"], height=1).pack(fill="x", padx=20, pady=15)

        # 폴더 선택
        tk.Label(sidebar, text="📂 스캔 폴더", font=("Segoe UI", 11, "bold"),
                 fg=_COLORS["text_primary"], bg=_COLORS["bg_sidebar"]).pack(anchor="w", padx=20)

        ff = tk.Frame(sidebar, bg=_COLORS["bg_sidebar"])
        ff.pack(fill="x", padx=20, pady=(8, 0))
        self.folder_label = tk.Label(ff, text="폴더를 선택하세요...", font=("Segoe UI", 9),
                                     fg=_COLORS["text_muted"], bg=_COLORS["bg_input"],
                                     anchor="w", padx=10, pady=8, wraplength=230)
        self.folder_label.pack(fill="x", pady=(0, 5))
        tk.Button(ff, text="폴더 찾아보기", font=("Segoe UI", 10, "bold"),
                  bg=_COLORS["bg_card"], fg=_COLORS["text_primary"],
                  activebackground=_COLORS["bg_hover"], activeforeground=_COLORS["text_primary"],
                  relief="flat", cursor="hand2", pady=8,
                  command=self._browse_folder).pack(fill="x")

        tk.Frame(sidebar, bg=_COLORS["border"], height=1).pack(fill="x", padx=20, pady=15)

        # 옵션
        tk.Label(sidebar, text="⚙️ 분석 옵션", font=("Segoe UI", 11, "bold"),
                 fg=_COLORS["text_primary"], bg=_COLORS["bg_sidebar"]).pack(anchor="w", padx=20)
        of = tk.Frame(sidebar, bg=_COLORS["bg_sidebar"])
        of.pack(fill="x", padx=20, pady=(8, 0))
        tk.Checkbutton(of, text="심층 스펙트럼 분석", variable=self.deep_analysis_var,
                       font=("Segoe UI", 10), fg=_COLORS["text_primary"], bg=_COLORS["bg_sidebar"],
                       selectcolor=_COLORS["bg_card"], activebackground=_COLORS["bg_sidebar"],
                       activeforeground=_COLORS["text_primary"]).pack(anchor="w", pady=2)
        tk.Checkbutton(of, text="하위 폴더 포함", variable=self.recursive_var,
                       font=("Segoe UI", 10), fg=_COLORS["text_primary"], bg=_COLORS["bg_sidebar"],
                       selectcolor=_COLORS["bg_card"], activebackground=_COLORS["bg_sidebar"],
                       activeforeground=_COLORS["text_primary"]).pack(anchor="w", pady=2)

        tk.Frame(sidebar, bg=_COLORS["border"], height=1).pack(fill="x", padx=20, pady=15)

        # 컨트롤 버튼 (스캔 / 일시중지 / 정지)
        btn_frame = tk.Frame(sidebar, bg=_COLORS["bg_sidebar"])
        btn_frame.pack(fill="x", padx=20)
        btn_frame.grid_columnconfigure(0, weight=3)
        btn_frame.grid_columnconfigure(1, weight=1)
        btn_frame.grid_columnconfigure(2, weight=1)

        self.scan_btn = tk.Button(btn_frame, text="▶ 스캔", font=("Segoe UI", 11, "bold"),
                                  bg=_COLORS["accent"], fg="#0f1923",
                                  activebackground=_COLORS["accent_hover"], activeforeground="#0f1923",
                                  relief="flat", cursor="hand2", pady=10, command=self._start_scan)
        self.scan_btn.grid(row=0, column=0, sticky="ew", padx=(0, 3))

        self.pause_btn = tk.Button(btn_frame, text="⏸", font=("Segoe UI", 13),
                                   bg=_COLORS["bg_card"], fg=_COLORS["suspicious"],
                                   activebackground=_COLORS["bg_hover"], activeforeground=_COLORS["suspicious"],
                                   relief="flat", cursor="hand2", pady=10, state="disabled",
                                   command=self._toggle_pause)
        self.pause_btn.grid(row=0, column=1, sticky="ew", padx=(0, 3))

        self.stop_btn = tk.Button(btn_frame, text="⏹", font=("Segoe UI", 13),
                                  bg=_COLORS["bg_card"], fg=_COLORS["upscaled"],
                                  activebackground=_COLORS["bg_hover"], activeforeground=_COLORS["upscaled"],
                                  relief="flat", cursor="hand2", pady=10, state="disabled",
                                  command=self._stop_scan)
        self.stop_btn.grid(row=0, column=2, sticky="ew")

        # 프로그레스
        pf = tk.Frame(sidebar, bg=_COLORS["bg_sidebar"])
        pf.pack(fill="x", padx=20, pady=(10, 0))
        self.progress_label = tk.Label(pf, text="", font=("Segoe UI", 9),
                                       fg=_COLORS["text_secondary"], bg=_COLORS["bg_sidebar"])
        self.progress_label.pack(anchor="w")
        self.progress_bar = ttk.Progressbar(pf, mode="determinate", length=260)
        self.progress_bar.pack(fill="x", pady=(4, 0))

        tk.Frame(sidebar, bg=_COLORS["border"], height=1).pack(fill="x", padx=20, pady=15)

        # 요약 카드
        sf_ = tk.Frame(sidebar, bg=_COLORS["bg_card"], padx=15, pady=12)
        sf_.pack(fill="x", padx=20)
        tk.Label(sf_, text="📊 분석 요약", font=("Segoe UI", 11, "bold"),
                 fg=_COLORS["text_primary"], bg=_COLORS["bg_card"]).pack(anchor="w")

        self.summary_labels = {}
        for key, (label, color) in {
            "total": ("전체 파일", _COLORS["text_primary"]),
            "genuine": ("✅ 진짜 무손실", _COLORS["genuine"]),
            "upscaled": ("❌ 업스케일됨", _COLORS["upscaled"]),
            "suspicious": ("⚠️ 의심스러움", _COLORS["suspicious"]),
            "invalid": ("🚫 유효하지 않음", _COLORS["invalid"]),
        }.items():
            row = tk.Frame(sf_, bg=_COLORS["bg_card"])
            row.pack(fill="x", pady=1)
            tk.Label(row, text=label, font=("Segoe UI", 9), fg=color, bg=_COLORS["bg_card"]).pack(side="left")
            lbl = tk.Label(row, text="0", font=("Segoe UI", 9, "bold"), fg=color, bg=_COLORS["bg_card"])
            lbl.pack(side="right")
            self.summary_labels[key] = lbl

        # 내보내기
        self.export_btn = tk.Button(sidebar, text="💾 JSON 내보내기", font=("Segoe UI", 10),
                                    bg=_COLORS["bg_card"], fg=_COLORS["text_primary"],
                                    activebackground=_COLORS["bg_hover"], activeforeground=_COLORS["text_primary"],
                                    relief="flat", cursor="hand2", pady=8,
                                    command=self._export_json, state="disabled")
        self.export_btn.pack(fill="x", padx=20, pady=(10, 5))

        # Spotify 내보내기
        self.spotify_btn = tk.Button(sidebar, text="🎵 Spotify URL 검색", font=("Segoe UI", 10),
                                     bg="#1DB954", fg="white",
                                     activebackground="#1ed760", activeforeground="white",
                                     relief="flat", cursor="hand2", pady=8,
                                     command=self._export_spotify, state="normal")
        self.spotify_btn.pack(fill="x", padx=20, pady=(5, 20))

    # ── 메인 영역 ──
    def _build_main_area(self):
        mf = tk.Frame(self.root, bg=_COLORS["bg_dark"])
        mf.grid(row=0, column=1, sticky="nsew")
        mf.grid_columnconfigure(0, weight=1)
        mf.grid_rowconfigure(0, weight=3)
        mf.grid_rowconfigure(1, weight=1)

        # 트리뷰
        tree_f = tk.Frame(mf, bg=_COLORS["bg_dark"])
        tree_f.grid(row=0, column=0, sticky="nsew", padx=15, pady=(15, 5))
        tree_f.grid_columnconfigure(0, weight=1)
        tree_f.grid_rowconfigure(1, weight=1)

        hdr = tk.Frame(tree_f, bg=_COLORS["bg_dark"])
        hdr.grid(row=0, column=0, sticky="ew")
        tk.Label(hdr, text="분석 결과", font=("Segoe UI", 14, "bold"),
                 fg=_COLORS["text_primary"], bg=_COLORS["bg_dark"]).pack(side="left")
        self.file_count_label = tk.Label(hdr, text="", font=("Segoe UI", 10),
                                         fg=_COLORS["text_secondary"], bg=_COLORS["bg_dark"])
        self.file_count_label.pack(side="right")

        cols = ("status", "filename", "samplerate", "bitdepth", "duration", "cutoff", "quality", "dr")
        self.tree = ttk.Treeview(tree_f, columns=cols, show="headings", selectmode="browse")
        for c, h, w in [("status","판정",120),("filename","파일명",280),("samplerate","샘플레이트",100),
                         ("bitdepth","비트뎁스",80),("duration","길이",70),("cutoff","컷오프(kHz)",100),
                         ("quality","품질(%)",80),("dr","DR(dB)",80)]:
            self.tree.heading(c, text=h)
            anc = "center" if c != "filename" and c != "status" else tk.W
            self.tree.column(c, width=w, minwidth=50, anchor=anc)

        sb = ttk.Scrollbar(tree_f, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=1, column=0, sticky="nsew")
        sb.grid(row=1, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        # 상세 패널
        det_f = tk.Frame(mf, bg=_COLORS["bg_card"])
        det_f.grid(row=1, column=0, sticky="nsew", padx=15, pady=(5, 15))
        det_f.grid_columnconfigure(0, weight=1)
        det_inner = tk.Frame(det_f, bg=_COLORS["bg_card"], padx=20, pady=15)
        det_inner.grid(row=0, column=0, sticky="nsew")
        det_inner.grid_columnconfigure(1, weight=1)

        tk.Label(det_inner, text="📋 파일 상세 정보", font=("Segoe UI", 12, "bold"),
                 fg=_COLORS["accent"], bg=_COLORS["bg_card"]).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0,10))

        self.detail_labels = {}
        for key, title, ri in [("file_path","파일 경로",0),("status_reason","판정 사유",1),
                                ("file_size","파일 크기",2),("channels","채널 수",3),
                                ("peak_amp","Peak Amplitude",4),("rms_level","RMS Level",5),
                                ("dynamic_range","Dynamic Range",6),("max_frequency","최대 주파수",7)]:
            co = 0 if ri % 2 == 0 else 2
            ar = ri // 2 + 1
            tk.Label(det_inner, text=f"{title}:", font=("Segoe UI", 9, "bold"),
                     fg=_COLORS["text_secondary"], bg=_COLORS["bg_card"], anchor="w"
                     ).grid(row=ar, column=co, sticky="w", padx=(0,8), pady=2)
            lbl = tk.Label(det_inner, text="—", font=("Segoe UI", 9),
                           fg=_COLORS["text_primary"], bg=_COLORS["bg_card"], anchor="w", wraplength=350)
            lbl.grid(row=ar, column=co+1, sticky="w", padx=(0,30), pady=2)
            self.detail_labels[key] = lbl

        self.detail_placeholder = tk.Label(det_inner, text="파일을 선택하면 상세 정보가 표시됩니다",
                                           font=("Segoe UI", 10), fg=_COLORS["text_muted"], bg=_COLORS["bg_card"])
        self.detail_placeholder.grid(row=1, column=0, columnspan=4, pady=20)

    # ── 스타일 ──
    def _configure_styles(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview", background=_COLORS["bg_dark"], foreground=_COLORS["text_primary"],
                         fieldbackground=_COLORS["bg_dark"], borderwidth=0, font=("Segoe UI", 9), rowheight=28)
        style.configure("Treeview.Heading", background=_COLORS["bg_card"], foreground=_COLORS["text_secondary"],
                         borderwidth=0, font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", _COLORS["bg_input"])], foreground=[("selected", _COLORS["accent"])])
        style.configure("TProgressbar", troughcolor=_COLORS["progress_bg"], background=_COLORS["accent"], borderwidth=0, thickness=6)
        for tag in ["genuine","upscaled","suspicious","invalid","error"]:
            self.tree.tag_configure(tag, foreground=_COLORS.get(tag, _COLORS["error"]))

    # ── 이벤트 ──
    def _browse_folder(self):
        folder = filedialog.askdirectory(title="FLAC 파일이 있는 폴더 선택")
        if folder:
            self.selected_folder = folder
            disp = folder if len(folder) < 40 else "..." + folder[-37:]
            self.folder_label.configure(text=disp, fg=_COLORS["text_primary"])

    def _start_scan(self):
        if self.is_scanning or not self.selected_folder:
            if not self.selected_folder:
                self.folder_label.configure(text="⚠️ 먼저 폴더를 선택하세요!", fg=_COLORS["upscaled"])
            return
        self.is_scanning = True
        self._stop_event.clear()
        self._pause_event.set()
        self.results = []
        self.tree.delete(*self.tree.get_children())
        self.scan_btn.configure(text="⏳ 스캔 중", state="disabled", bg=_COLORS["text_muted"])
        self.pause_btn.configure(state="normal", text="⏸")
        self.stop_btn.configure(state="normal")
        self.export_btn.configure(state="disabled")
        self.progress_bar["value"] = 0
        for lbl in self.summary_labels.values():
            lbl.configure(text="0")
        threading.Thread(target=self._scan_worker, daemon=True).start()

    def _toggle_pause(self):
        """일시중지 / 재개 토글"""
        if self._pause_event.is_set():
            # 일시중지
            self._pause_event.clear()
            self.pause_btn.configure(text="▶", fg=_COLORS["genuine"])
            self.progress_label.configure(text=self.progress_label.cget("text").split(" |")[0] + " | ⏸ 일시중지됨")
        else:
            # 재개
            self._pause_event.set()
            self.pause_btn.configure(text="⏸", fg=_COLORS["suspicious"])

    def _stop_scan(self):
        """스캔 정지 — 즉시 중단"""
        self._stop_event.set()
        self._pause_event.set()  # 일시중지 상태에서도 빠져나오도록
        if self._executor:
            self._executor.shutdown(wait=False, cancel_futures=True)
        self.progress_label.configure(text="⏹ 스캔이 중지되었습니다")

    def _scan_worker(self):
        from concurrent.futures import ThreadPoolExecutor, as_completed
        
        folder = self.selected_folder
        deep = self.deep_analysis_var.get()
        recursive = self.recursive_var.get()

        flac_files = []
        if recursive:
            for root, dirs, files in os.walk(folder):
                for f in files:
                    if f.lower().endswith('.flac'):
                        flac_files.append(os.path.join(root, f))
        else:
            for f in os.listdir(folder):
                if f.lower().endswith('.flac'):
                    flac_files.append(os.path.join(folder, f))

        total = len(flac_files)
        if total == 0:
            self.root.after(0, self._scan_done, [])
            return

        self.root.after(0, lambda: self.file_count_label.configure(text=f"총 {total}개 파일 발견"))

        results = []
        count = 0
        max_workers = min(os.cpu_count() or 4, 8, total)
        
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures = {self._executor.submit(analyze_flac_file, fp, deep): fp for fp in flac_files}
            for future in as_completed(futures):
                # 정지 체크
                if self._stop_event.is_set():
                    break
                # 일시중지 체크 (블로킹 대기)
                self._pause_event.wait()
                if self._stop_event.is_set():
                    break
                try:
                    result = future.result(timeout=30)
                    results.append(result)
                    count += 1
                    self.root.after(0, self._add_row, result)
                    self.root.after(0, self._set_progress, count, total)
                except Exception:
                    count += 1
                    self.root.after(0, self._set_progress, count, total)
        finally:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

        self.root.after(0, self._scan_done, results)

    def _add_row(self, r: FlacAnalysisResult):
        tag = r.status.value
        vals = (
            _STATUS_LABELS.get(r.status, "❓"), r.file_name,
            str(r.sample_rate) if r.sample_rate else "—",
            str(r.bit_depth) if r.bit_depth else "—",
            f"{int(r.duration//60)}:{int(r.duration%60):02d}" if r.duration else "",
            f"{r.frequency_cutoff/1000:.1f}" if r.frequency_cutoff else "—",
            f"{r.spectrum_quality_score:.0f}" if r.spectrum_quality_score else "—",
            f"{r.dynamic_range:.1f}" if r.dynamic_range is not None else "—",
        )
        self.tree.insert("", "end", values=vals, tags=(tag,))

    def _set_progress(self, cur, tot):
        pct = cur / tot * 100
        self.progress_bar["value"] = pct
        self.progress_label.configure(text=f"{cur}/{tot} 파일 분석됨 ({pct:.0f}%)")

    def _scan_done(self, results):
        from tkinter import messagebox
        self.results = results
        self.is_scanning = False
        self.scan_btn.configure(text="▶ 스캔", state="normal", bg=_COLORS["accent"])
        self.pause_btn.configure(state="disabled", text="⏸", fg=_COLORS["suspicious"])
        self.stop_btn.configure(state="disabled")
        if not results:
            self.progress_label.configure(text="⚠️ FLAC 파일을 찾을 수 없습니다")
            return
        stopped = self._stop_event.is_set()
        
        # 요약 업데이트
        total = len(results)
        self.summary_labels["total"].configure(text=str(total))
        self.summary_labels["genuine"].configure(text=str(sum(1 for r in results if r.status == VerificationStatus.GENUINE)))
        self.summary_labels["upscaled"].configure(text=str(sum(1 for r in results if r.status == VerificationStatus.UPSCALED)))
        self.summary_labels["suspicious"].configure(text=str(sum(1 for r in results if r.status == VerificationStatus.SUSPICIOUS)))
        self.summary_labels["invalid"].configure(text=str(sum(1 for r in results if r.status == VerificationStatus.INVALID)))
        
        if stopped:
            msg = f"⏹ 중지됨 — {total}개 파일 분석됨 (부분 결과)"
            self.progress_label.configure(text=msg)
            self.export_btn.configure(state="normal")
            self.spotify_btn.configure(state="normal")
            # 정지 시 내보내기 확인 다이얼로그
            if messagebox.askyesno(
                "스캔 중지됨",
                f"스캔이 중지되었습니다.\n"
                f"현재까지 {total}개 파일이 분석되었습니다.\n\n"
                f"부분 결과를 JSON으로 내보내시겠습니까?",
                icon="question"
            ):
                self._export_json()
        else:
            self.progress_label.configure(text=f"✅ {total}개 파일 분석 완료!")
            self.export_btn.configure(state="normal")
            self.spotify_btn.configure(state="normal")

    def _on_tree_select(self, event):
        sel = self.tree.selection()
        if not sel:
            return
        fname = self.tree.item(sel[0])["values"][1]
        result = next((r for r in self.results if r.file_name == fname), None)
        if result:
            self._show_details(result)

    def _show_details(self, r: FlacAnalysisResult):
        self.detail_placeholder.grid_forget()
        sz = f"{r.file_size/(1024*1024):.1f} MB" if r.file_size > 1024*1024 else f"{r.file_size/1024:.1f} KB" if r.file_size > 0 else "—"
        self.detail_labels["file_path"].configure(text=r.file_path)
        self.detail_labels["status_reason"].configure(text=r.status_reason, fg=_STATUS_COLORS.get(r.status, _COLORS["text_primary"]))
        self.detail_labels["file_size"].configure(text=sz)
        self.detail_labels["channels"].configure(text=f"{r.channels}ch" if r.channels else "—")
        self.detail_labels["peak_amp"].configure(text=f"{r.peak_amplitude:.1f} dB" if r.peak_amplitude is not None else "—")
        self.detail_labels["rms_level"].configure(text=f"{r.rms_level:.1f} dB" if r.rms_level is not None else "—")
        self.detail_labels["dynamic_range"].configure(text=f"{r.dynamic_range:.1f} dB" if r.dynamic_range is not None else "—")
        self.detail_labels["max_frequency"].configure(text=f"{r.max_frequency/1000:.1f} kHz" if r.max_frequency else "—")

    def _export_json(self):
        if not self.results:
            return
        path = filedialog.asksaveasfilename(title="분석 결과 저장", defaultextension=".json",
                                            filetypes=[("JSON", "*.json")], initialfile="flac_analysis_results.json")
        if path:
            export_results(self.results, path)
            self.progress_label.configure(text=f"💾 저장 완료: {os.path.basename(path)}")

    def _export_spotify(self):
        """Spotify Finder App 다이렉트 실행"""
        self._run_spotify_finder_app()

    def _run_spotify_finder_app(self):
        """별도의 Python 서브프로세스로 spotify_finder.py를 실행합니다."""
        import subprocess
        script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spotify_finder.py")
        if os.path.exists(script_path):
            subprocess.Popen([sys.executable, script_path])
        else:
            from tkinter import messagebox
            messagebox.showerror("실행 오류", f"다음 스크립트를 찾을 수 없습니다:\n{script_path}")

    def run(self):
        self.root.mainloop()
# ═══════════════════════════════════════════════════════════════════════════════
# 엔트리포인트 — 인수 없으면 GUI, 인수 있으면 CLI
# ═══════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    if len(sys.argv) > 1:
        main_cli()
    else:
        app = FlacCheckerGUI()
        app.run()
