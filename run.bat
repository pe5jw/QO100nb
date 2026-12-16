@echo off
rem Installs the package once and starts the console
pip install -e . || goto :eof
python -m qo100nb ui
