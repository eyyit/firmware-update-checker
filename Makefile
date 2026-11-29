.PHONY: check test syntax

AVAILABLE_TESTS := test_email_formatting.py test_notify.py test_rollout.py test_weekly.py \
	$(if $(wildcard release_devices.py),test_release_devices.py) \
	$(if $(wildcard orchestrate.py),test_orchestrate.py)

check: test syntax

test:
	python3 -B -m unittest $(AVAILABLE_TESTS) -v

syntax:
	bash -n run-weekly.sh
	bash -n run-scheduled.sh
	bash -n ensure-network.sh
