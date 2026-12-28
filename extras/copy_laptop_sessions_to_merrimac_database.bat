call %NB_INSTALL%\.venv\Scripts\activate.bat
call python %NB_INSTALL%\extras\copy_laptop_sessions_to_merrimac_database.py --merrimac-creds=%NB_INSTALL%\extras\perf\db_credentials.merrimac.json %*
exit /b %ERRORLEVEL%
