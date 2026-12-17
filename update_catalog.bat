@echo off

setlocal EnableDelayedExpansion

chcp 65001 >nul

cd /d "%~dp0"



set "WAIT_SECONDS=600"

set "RATING_BACKFILL_BATCH=250"

set "RUN_NUM=0"

set "LOG_DIR=logs"

set "LOCK_FILE=%LOG_DIR%\updater.lock"



if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"



:: Single-instance lock check (handles stale locks automatically if previous run crashed)

for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "$myPid=(Get-CimInstance Win32_Process -Filter ('ProcessId='+$PID)).ParentProcessId; $lf='%LOCK_FILE%'; if (Test-Path $lf) { $old=(Get-Content $lf -ErrorAction SilentlyContinue | Select-Object -First 1); if ($old -match '^\d+$' -and (Get-Process -Id ([int]$old) -ErrorAction SilentlyContinue)) { Write-Output ('BUSY:'+$old); exit 0 } }; Set-Content -Path $lf -Value $myPid -Encoding ASCII; Write-Output ('OK:'+$myPid)"`) do set "LOCK_RES=%%P"



if /i "!LOCK_RES:~0,5!"=="BUSY:" (

    echo [WARN] OTTGEO Updater ukve gashvebulia ^(PID !LOCK_RES:~5!^). Meore kopia gacherda.

    pause

    exit /b 1

)

set "MY_PID=!LOCK_RES:~3!"



:: Persistent background anti-sleep (ES_CONTINUOUS | ES_SYSTEM_REQUIRED = 0x80000001; keeps PC awake without forcing monitor on)

:: Auto-exits cleanly as soon as this cmd window closes.

start "" /b powershell -NoProfile -WindowStyle Hidden -Command "$code='[DllImport(\"kernel32.dll\")] public static extern uint SetThreadExecutionState(uint esFlags);'; $t=Add-Type -MemberDefinition $code -Name S -Namespace W -PassThru; while (Get-Process -Id !MY_PID! -ErrorAction SilentlyContinue) { $t::SetThreadExecutionState(0x80000001) | Out-Null; Start-Sleep -Seconds 60 }" >nul 2>&1



echo ================================================================

echo   OTTGEO Multi-Source VOD Auto-Updater (Every 10 Min)

echo   Sources: profiles\*.json  -^>  raw_sources\*  -^>  docs\

echo   PID: !MY_PID!  ^|  Logs: %LOG_DIR%\updater_YYYY-MM-DD.log

echo   Gachereba: Ctrl+C an fanjris daxurva (monacemebi ar ikargeba)

echo ================================================================



:LOOP

set /a RUN_NUM+=1



:: Daily log file + auto-prune logs older than 7 days

for /f "usebackq delims=" %%D in (`powershell -NoProfile -Command "(Get-Date).ToString('yyyy-MM-dd')"`) do set "TODAY=%%D"

set "LOG_FILE=%LOG_DIR%\updater_!TODAY!.log"

powershell -NoProfile -Command "Get-ChildItem -Path '%LOG_DIR%' -Filter 'updater_*.log' -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-7) } | Remove-Item -Force -ErrorAction SilentlyContinue" >nul 2>&1



call :LOG "================================================================"

call :LOG "[RUN #!RUN_NUM!] Dackeba: %DATE% %TIME%"

call :LOG "================================================================"



for %%F in (profiles\*.json) do (

    python -c "import json,os,sys; p=sys.argv[1]; bn=os.path.basename(p).lower(); bad_sfx=('.example.json','.sample.json','.bak.json','.backup.json'); sys.exit(2) if (any(bn.endswith(s) for s in bad_sfx) or ' - copy' in bn or bn.startswith('_')) else None; d=json.load(open(p,encoding='utf-8-sig')); sys.exit(1) if not isinstance(d,dict) else None; sys.exit(2) if d.get('enabled', True) is False else None; dd=(d.get('docs_dir') or '').strip().replace('\\','/').strip('/'); sys.exit(3) if (not dd or dd.lower()=='docs' or '..' in dd.split('/') or os.path.isabs(dd) or (len(dd)>=2 and dd[1]==':')) else None; sys.exit(0)" "%%F" >nul 2>&1

    set "PROF_RC=!errorlevel!"

    if !PROF_RC! equ 0 (

        call :LOG "--- [RUN] Profile: %%F ---"

        set "DOCS_DIR="

        set "STATE_FILE="

        set "BASE_URL="

        set "SITE_CONFIG=%%F"

        python scripts\build_vod.py

        set "BUILD_RC=!errorlevel!"

        if !BUILD_RC! neq 0 (

            call :LOG "[WARN] build_vod.py exited with code !BUILD_RC! for %%F"

        )

    ) else if !PROF_RC! equ 2 (

        call :LOG "--- [SKIP] Disabled or template profile: %%F ---"

    ) else if !PROF_RC! equ 3 (

        call :LOG "[WARN] Unsafe/missing docs_dir in profile: %%F - skipped to protect docs\"

    ) else (

        call :LOG "[ERROR] Invalid JSON in profile: %%F (exit !PROF_RC!) - skipped"

    )

)



set "SITE_CONFIG="

set "DOCS_DIR="

set "STATE_FILE="

set "BASE_URL="



call :LOG "--- [MERGE] Merging all enabled profiles into unified docs\ ---"

python scripts\merge_catalogs.py

set "MERGE_RC=!errorlevel!"



if !MERGE_RC! equ 2 (

    call :LOG "[ABORT] Drop Guard blocked publish - docs\ untouched, skipping Git push."

    goto WAIT

)

if !MERGE_RC! neq 0 (

    call :LOG "[ERROR] merge_catalogs.py failed (exit !MERGE_RC!) - skipping Git push."

    goto WAIT

)



if exist "scripts\verify_catalog.py" (

    call :LOG "--- [VERIFY] Running post-merge segment & health check (quarantine.json) ---"

    python scripts\verify_catalog.py

    set "VERIFY_RC=!errorlevel!"

    if !VERIFY_RC! equ 2 (

        call :LOG "[ABORT] Verify Drop Guard blocked publish - docs\ untouched, skipping Git push."

        goto WAIT

    )

    if !VERIFY_RC! neq 0 (

        call :LOG "[ERROR] verify_catalog.py failed (exit !VERIFY_RC!) - skipping Git push."

        goto WAIT

    )

)



:: Stage ONLY unified catalog files in docs\ (movies_index.json, catalog.json, and strict movies_p&lt;N&gt;.json)

python -c "import glob,re,subprocess; rx=re.compile(r'^docs/movies_p\d+\.json$'); tr=subprocess.check_output(['git','ls-files','docs/'],text=True).splitlines(); pr=[p.replace('\\','/') for p in glob.glob('docs/movies_p*.json')]; tg=['docs/movies_index.json','docs/catalog.json']+sorted({p for p in tr+pr if rx.match(p)}); subprocess.run(['git','add','-A','--']+tg,check=True)"

git diff --cached --quiet

if !errorlevel! neq 0 (

    git commit -m "chore: auto update unified VOD catalog (run #!RUN_NUM!)"

    if !errorlevel! neq 0 (

        call :LOG "[WARN] git commit failed - retrying next cycle."

        goto WAIT

    )

) else (

    call :LOG "[INFO] RUN #!RUN_NUM! - docs\ ar shecvlila."

)



:: Always check for unpushed local commits (recovers cleanly if a previous push/rebase failed)

set "AHEAD_COUNT=0"

for /f "usebackq delims=" %%A in (`git rev-list --count origin/main..HEAD 2^>nul`) do set "AHEAD_COUNT=%%A"



if !AHEAD_COUNT! gtr 0 (

    call :LOG "[GIT] Syncing !AHEAD_COUNT! pending commit(s) to origin/main..."

    git pull --rebase --autostash origin main

    if !errorlevel! neq 0 (

        call :LOG "[WARN] git pull --rebase failed - aborting rebase, retrying next cycle."

        git rebase --abort 2>nul

    ) else (

        git push origin main

        if !errorlevel! equ 0 (

            call :LOG "[OK] RUN #!RUN_NUM! warmatebit ganaxlda da aitvirta GitHub-ze (%TIME%)"

        ) else (

            call :LOG "[WARN] git push failed - retrying next cycle."

        )

    )

) else (

    call :LOG "[INFO] RUN #!RUN_NUM! - GitHub ukve sinqronizebulia."

)



:WAIT

call :LOG "[WAIT] Shemdegi gashveba 10 wutshi (%WAIT_SECONDS% cami)... (Ctrl+C gacherebistvis)"

timeout /t %WAIT_SECONDS% /nobreak

goto LOOP



:LOG

set "MSG=%~1"

echo !MSG!

echo [%DATE% %TIME%] !MSG!>>"%LOG_FILE%"

exit /b 0

