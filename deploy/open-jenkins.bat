@echo off
rem Opens the shared Jenkins (taplend + fyno-webhook jobs) through an SSH tunnel.
rem Jenkins is not reachable from the internet on purpose: it can deploy to the whole server.
rem The tunnel window asks for the server's root password (or uses your SSH key).
rem Keep the "Jenkins tunnel" window open while you use Jenkins; close it to disconnect.
set SERVER=root@216.48.183.171
start "Jenkins tunnel - keep open" ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 18080:localhost:8080 %SERVER%
echo Enter the server password in the "Jenkins tunnel" window, then press any key here...
pause >nul
start "" http://localhost:18080/
