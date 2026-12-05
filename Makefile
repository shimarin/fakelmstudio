# fakelmstudio — LM Studio discovery-spoofing proxy for OpenCode
#
# make install           Install the proxy to ~/.local/bin/fakelmstudio and
#                        the systemd user unit, then reload the user manager.
# make uninstall         Remove both (disabling the unit first).
# make start|stop|restart|status
#                        Convenience wrappers around systemctl --user.

BINDIR       := $(HOME)/.local/bin
SYSTEMD_USER := $(HOME)/.config/systemd/user
SERVICE      := fakelmstudio.service

.PHONY: install uninstall start stop restart status

install:
	install -Dm755 proxy.py $(BINDIR)/fakelmstudio
	install -Dm644 $(SERVICE) $(SYSTEMD_USER)/$(SERVICE)
	systemctl --user daemon-reload
	@echo
	@echo "Installed:"
	@echo "  $(BINDIR)/fakelmstudio"
	@echo "  $(SYSTEMD_USER)/$(SERVICE)"
	@echo
	@echo "Enable at login and start now:"
	@echo "  systemctl --user enable --now $(SERVICE)"

uninstall:
	-systemctl --user disable --now $(SERVICE)
	rm -f $(BINDIR)/fakelmstudio $(SYSTEMD_USER)/$(SERVICE)
	systemctl --user daemon-reload

start:
	systemctl --user start $(SERVICE)

stop:
	systemctl --user stop $(SERVICE)

restart:
	systemctl --user restart $(SERVICE)

status:
	systemctl --user status $(SERVICE) --no-pager