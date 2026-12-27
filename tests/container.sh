#!/bin/bash
# All the checks in a fresh container, mounted on /src: INSTALL holds the command that installs the packages.
set -e
eval "$INSTALL" > /tmp/install.log 2>&1 || { tail -n 40 /tmp/install.log; exit 1; }
useradd -m tester
cat > /tmp/checks.sh <<'CHECKS'
set -e
cp -r /src ~/app
cd ~/app
python3 --version
failed=0
# One process for each file, four at a time.
ls tests/test_*.py | xargs -P 4 -I{} sh -c '
    if python3 -m unittest discover -s tests -p "$(basename {})" > /tmp/out-$(basename {}).txt 2>&1; then
        echo "$(basename {}): $(tail -n 1 /tmp/out-$(basename {}).txt)"
    else
        tail -n 40 /tmp/out-$(basename {}).txt; exit 1
    fi' || failed=1
test "$failed" -eq 0
xvfb-run -a python3 tests/window_probe.py
./install.sh
CHECKS
chmod 644 /tmp/checks.sh
su tester -c "bash /tmp/checks.sh"
