#!/bin/sh
set -e

INSTALL_DIR="/opt/huya-lunbo-iptv"
PORT="${1:-8799}"

mkdir -p "$INSTALL_DIR"
cp -f huya_lunbo_server.py "$INSTALL_DIR/huya_lunbo_server.py"
chmod +x "$INSTALL_DIR/huya_lunbo_server.py"

cat <<EOF > /etc/init.d/huya_lunbo
#!/bin/sh /etc/rc.common
START=99
STOP=10
USE_PROCD=1

start_service() {
    procd_open_instance
    procd_set_param command /usr/bin/python3 $INSTALL_DIR/huya_lunbo_server.py --port $PORT
    procd_set_param respawn 3600 5 5
    procd_set_param stdout 1
    procd_set_param stderr 1
    procd_close_instance
}
EOF

chmod +x /etc/init.d/huya_lunbo
/etc/init.d/huya_lunbo enable
/etc/init.d/huya_lunbo restart
echo "Installed! M3U URL: http://<router-ip>:$PORT/iptv/lunbo.m3u"
