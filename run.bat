@echo off
chcp 65001 >nul
title FLAC Quality Checker

echo ============================================
echo   🎵 FLAC Quality Checker 실행
echo ============================================
echo.

:: Python 설치 확인
python --version >nul 2>&1
if errorlevel 1 (
    echo ❌ Python이 설치되어 있지 않습니다.
    echo    https://www.python.org/downloads/ 에서 설치하세요.
    echo.
    pause
    exit /b 1
)

:: 필수 라이브러리 자동 설치
echo 📦 필수 라이브러리 확인 중...
pip install -q -r "%~dp0requirements.txt" 2>nul
echo ✅ 라이브러리 준비 완료!
echo.

:: 실행
echo 🚀 프로그램을 시작합니다...
python "%~dp0flac_checker.py"

pause
