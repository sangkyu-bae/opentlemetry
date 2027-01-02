rm -f /run/rsyslogd.pid   # 강제로 죽인 뒤 다시 뜰 때 남아 있다
exec rsyslogd -n
