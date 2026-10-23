@echo off
set JMETER=C:\apache-jmeter-5.6.3\bin\jmeter.bat
set JMX=%~dp0..\jmeter\login_extension_call_test.jmx

set OUT=%~dp0..\results
set TS=%date:~-4%%date:~3,2%%date:~0,2%_%time:~0,2%%time:~3,2%%time:~6,2%
set TS=%TS: =0%

set RUN_DIR=%OUT%\run_%TS%
set JTL=%RUN_DIR%\results.jtl
set REPORT=%RUN_DIR%\html

mkdir "%RUN_DIR%"

call "%JMETER%" -n -t "%JMX%" -l "%JTL%" -e -o "%REPORT%"

echo DONE > "%RUN_DIR%\done.txt"

echo %RUN_DIR% > "%OUT%\last_run.txt"

exit /b 0
