#!/bin/bash


cd "$(dirname "$(readlink -f "$0")")/.." || exit 1
cp defaults/app.db app.db || exit 1
sudo chown $(whoami) app.db
sudo rm -r /library/
sudo mkdir -p /library/calibre-web
sudo mkdir /library/downloads/
sudo cp defaults/metadata.db /library/calibre-web/metadata.db
sudo cp defaults/metadata_db_prefs_backup.json /library/calibre-web/
sudo chown $(whoami) /library/calibre-web
sudo chown $(whoami) /library/calibre-web/metadata.db
sudo chown $(whoami) /library/calibre-web/metadata_db_prefs_backup.json
sudo chown $(whoami) /library/downloads/
sudo mkdir -p /var/log/calibre-web
sudo touch /var/log/calibre-web/calibre-web.log
sudo chown $(whoami) /var/log/calibre-web
sudo chown $(whoami) /var/log/calibre-web/calibre-web.log
