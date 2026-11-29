"""Tests for the MQTT component."""

from __future__ import annotations

import ssl
from unittest.mock import MagicMock, call, patch

import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from redreactor.helpers.emitter import EventEmitter

CLIENT = "redreactor.components.mqtt.mqtt.Client"
SUCCESS = ReasonCode(PacketTypes.CONNACK, identifier=0)
NOT_AUTHORIZED = ReasonCode(PacketTypes.CONNACK, identifier=135)


@pytest.fixture(autouse=True)
def reset_mqtt_events():
    """Reset the class-level MQTT EventEmitter before and after each test."""
    from redreactor.components.mqtt import MQTT

    MQTT.event = EventEmitter()
    yield
    MQTT.event = EventEmitter()


def _make_mqtt(static_config, exit_on_fail: bool = True):
    from redreactor.components.mqtt import MQTT

    with patch(CLIENT) as mock_client_class:
        mqtt = MQTT(static_config, exit_on_fail=exit_on_fail)

    return mqtt, mock_client_class.return_value


def test_last_will_is_set_before_the_first_connect(static_config):
    """The Last Will must be in the first CONNECT packet, not only on reconnects."""
    mqtt, client = _make_mqtt(static_config)

    mqtt.connect("127.0.0.1", 1883, 60)

    names = [name for name, _, _ in client.mock_calls]
    assert "will_set" in names
    assert names.index("will_set") < names.index("connect")
    client.will_set.assert_called_once_with(
        topic="redreactor/redreactor/status",
        payload="offline",
        qos=1,
        retain=True,
    )


def test_on_connect_publishes_retained_online_status(static_config):
    """Connecting replaces any retained offline status straight away."""
    mqtt, client = _make_mqtt(static_config)

    mqtt._mqtt_on_connect(client, None, None, SUCCESS)

    client.publish.assert_called_once_with(
        topic="redreactor/redreactor/status",
        payload="online",
        qos=1,
        retain=True,
    )


def test_publish_event_passes_qos_and_retain(static_config):
    """The publish event forwards qos and retain to paho."""
    from redreactor.components.mqtt import MQTT

    _, client = _make_mqtt(static_config)

    MQTT.event.emit("publish", topic="a/b", payload="x", qos=1, retain=True)

    client.publish.assert_called_once_with(
        topic="a/b",
        payload="x",
        qos=1,
        retain=True,
    )


def test_disconnect_event_disconnects_client(static_config):
    """The disconnect event ends the paho loop by disconnecting."""
    from redreactor.components.mqtt import MQTT

    _, client = _make_mqtt(static_config)

    MQTT.event.emit("disconnect")

    client.disconnect.assert_called_once_with()


@pytest.mark.parametrize(
    "error",
    [ConnectionRefusedError(), TimeoutError(), OSError("Network is unreachable")],
)
def test_connect_failure_exits_non_zero(static_config, error):
    """A failed connect exits with 1 so systemd's Restart=on-failure retries."""
    mqtt, client = _make_mqtt(static_config, exit_on_fail=True)
    client.connect.side_effect = error

    with pytest.raises(SystemExit) as exit_info:
        mqtt.connect("127.0.0.1", 1883, 60)

    assert exit_info.value.code == 1
    client.loop_forever.assert_not_called()


def test_connect_failure_retries_when_exit_on_fail_disabled(static_config):
    """With exit_on_fail disabled, paho is told to keep retrying the first connect."""
    mqtt, client = _make_mqtt(static_config, exit_on_fail=False)
    client.connect.side_effect = ConnectionRefusedError()

    mqtt.connect("127.0.0.1", 1883, 60)

    assert client.loop_forever.call_args == call(retry_first_connection=True)


def test_connect_success_runs_loop_forever(static_config):
    """A successful connect hands control to paho's loop_forever."""
    mqtt, client = _make_mqtt(static_config, exit_on_fail=True)
    client.connect.return_value = MagicMock()

    mqtt.connect("127.0.0.1", 1883, 60)

    client.loop_forever.assert_called_once_with(retry_first_connection=False)


def test_on_connect_reaches_real_listeners(static_config, dynamic_config, mock_ina):
    """Every component's on_connect listener accepts what MQTT passes it.

    The listeners name their parameters `_client`, `_userdata`, ..., so the
    event must not be emitted with keyword arguments.
    """
    from redreactor.components.commander import Commander
    from redreactor.components.homeassistant import Homeassistant
    from redreactor.components.monitor import Monitor

    mqtt, client = _make_mqtt(static_config)
    with patch(
        "redreactor.components.monitor.monitor.INA219",
        return_value=mock_ina,
    ):
        monitor = Monitor(static_config, dynamic_config)
    monitor.monitor_timer.stop()
    Commander(static_config, dynamic_config, monitor)
    homeassistant = Homeassistant(static_config, dynamic_config)

    with (
        patch.object(monitor.report_timer, "start") as report_start,
        patch.object(
            homeassistant.configuration_report_timer,
            "start",
        ) as discovery_start,
    ):
        mqtt._mqtt_on_connect(client, None, None, SUCCESS)

    report_start.assert_called_once()
    discovery_start.assert_called_once()
    client.subscribe.assert_called()


def test_on_message_reaches_commander(static_config, dynamic_config):
    """A message received by MQTT reaches the Commander listener."""
    from redreactor.components.commander import Commander

    mqtt, client = _make_mqtt(static_config)
    Commander(static_config, dynamic_config, MagicMock())
    message = MagicMock()
    message.topic = "redreactor/redreactor/set/report_interval"
    message.payload = b"60"

    mqtt._mqtt_on_message(client, None, message)

    assert dynamic_config.data["report_interval"] == 60


def test_refused_connection_does_not_notify_listeners(static_config):
    """A failed CONNACK is logged and does not start the components."""
    from redreactor.components.mqtt import MQTT

    mqtt, client = _make_mqtt(static_config)
    connected = []
    MQTT.event.on("on_connect", lambda *args: connected.append(args))

    mqtt._mqtt_on_connect(client, None, None, NOT_AUTHORIZED)

    assert not connected
    client.publish.assert_not_called()


def test_client_uses_callback_api_version_2(static_config):
    """The deprecated paho callback API version 1 is not used."""
    from paho.mqtt.enums import CallbackAPIVersion

    from redreactor.components.mqtt import MQTT

    with patch(CLIENT) as mock_client_class:
        MQTT(static_config)

    assert (
        mock_client_class.call_args.kwargs["callback_api_version"]
        == CallbackAPIVersion.VERSION2
    )


@pytest.mark.parametrize("version", [4, "abc"])
def test_invalid_mqtt_version_exits(static_config, version):
    """An MQTT version other than 3 or 5 exits instead of failing later."""
    from redreactor.components.mqtt import MQTT

    static_config["mqtt"]["version"] = version

    with patch(CLIENT), pytest.raises(SystemExit) as exit_info:
        MQTT(static_config, exit_on_fail=False)

    assert exit_info.value.code == 1


def test_tls_is_off_by_default(static_config):
    """Without TLS configuration the connection is not encrypted."""
    _, client = _make_mqtt(static_config)

    client.tls_set.assert_not_called()


def test_tls_is_configured_before_connect(static_config):
    """Enabled TLS passes the certificate paths to paho before connecting."""
    static_config["mqtt"]["tls"] = {
        "enabled": True,
        "ca_certs": "/ssl/ca.crt",
        "certfile": "/ssl/client.crt",
        "keyfile": "/ssl/client.key",
        "insecure": False,
    }
    mqtt, client = _make_mqtt(static_config)
    mqtt.connect("127.0.0.1", 8883, 60)

    client.tls_set.assert_called_once_with(
        ca_certs="/ssl/ca.crt",
        certfile="/ssl/client.crt",
        keyfile="/ssl/client.key",
    )
    client.tls_insecure_set.assert_not_called()
    names = [name for name, _, _ in client.mock_calls]
    assert names.index("tls_set") < names.index("connect")


def test_tls_empty_paths_use_system_certificates(static_config):
    """Empty paths (as Home Assistant app options give) mean "not set"."""
    static_config["mqtt"]["tls"] = {"enabled": True, "ca_certs": ""}
    _, client = _make_mqtt(static_config)

    client.tls_set.assert_called_once_with(ca_certs=None, certfile=None, keyfile=None)


def test_tls_insecure_disables_hostname_check(static_config):
    """The insecure option turns off hostname verification, for testing only."""
    static_config["mqtt"]["tls"] = {"enabled": True, "insecure": True}
    _, client = _make_mqtt(static_config)

    client.tls_insecure_set.assert_called_once_with(True)


def test_tls_configuration_error_exits(static_config):
    """A missing certificate file stops the service instead of going unencrypted."""
    static_config["mqtt"]["tls"] = {"enabled": True, "ca_certs": "/missing.crt"}

    from redreactor.components.mqtt import MQTT

    with patch(CLIENT) as mock_client_class:
        mock_client_class.return_value.tls_set.side_effect = FileNotFoundError
        with pytest.raises(SystemExit) as exit_info:
            MQTT(static_config, exit_on_fail=False)

    assert exit_info.value.code == 1


def test_login_is_set_when_a_user_is_configured(static_config):
    """A configured user and password are sent to the broker."""
    _, client = _make_mqtt(static_config)

    client.username_pw_set.assert_called_once_with("test", "test")


@pytest.mark.parametrize("user", ["", None])
def test_empty_user_connects_anonymously(static_config, user):
    """Without a user no login is sent, rather than an empty username."""
    static_config["mqtt"]["user"] = user
    static_config["mqtt"]["password"] = ""

    _, client = _make_mqtt(static_config)

    client.username_pw_set.assert_not_called()


def test_user_without_password_sends_no_password(static_config):
    """A user with an empty password logs in with no password."""
    static_config["mqtt"]["password"] = ""

    _, client = _make_mqtt(static_config)

    client.username_pw_set.assert_called_once_with("test", None)


def test_connect_failure_is_logged_without_a_traceback(static_config, caplog):
    """The reason is logged on one line, a traceback only buried it."""
    mqtt, client = _make_mqtt(static_config, exit_on_fail=False)
    client.connect.side_effect = ConnectionRefusedError(111, "Connection refused")

    mqtt.connect("127.0.0.1", 1883, 60)

    assert "Connection refused" in caplog.text
    assert "Traceback" not in caplog.text


def test_failed_reconnects_are_logged_once_per_outage(static_config, caplog):
    """Paho only logs failed reconnects at debug, so they are logged here.

    Once per outage, or when the reason changes, so a broker that is down for
    hours doesn't fill the log.
    """
    mqtt, client = _make_mqtt(static_config, exit_on_fail=False)
    assert client.on_connect_fail == mqtt._mqtt_on_connect_fail

    for _ in range(3):
        mqtt._mqtt_on_connect_fail(client, None)
    assert caplog.text.count("Unable to connect to the MQTT Broker") == 1

    mqtt._mqtt_on_connect(client, None, None, SUCCESS)
    mqtt._mqtt_on_connect_fail(client, None)
    assert caplog.text.count("Unable to connect to the MQTT Broker (") == 2  # noqa: PLR2004


def _fail_reconnect(mqtt, client, error):
    """Call on_connect_fail the way paho does, inside its except block."""
    try:
        raise error
    except OSError:
        mqtt._mqtt_on_connect_fail(client, None)


def test_failed_reconnects_log_the_reason(static_config, caplog):
    """The reason paho hides is read from the exception being handled."""
    mqtt, client = _make_mqtt(static_config, exit_on_fail=False)

    _fail_reconnect(mqtt, client, ConnectionRefusedError(111, "Connection refused"))

    assert "Connection refused" in caplog.text


def test_failed_reconnects_log_again_when_the_reason_changes(static_config, caplog):
    """A new reason is logged straight away, the same one is not repeated."""
    mqtt, client = _make_mqtt(static_config, exit_on_fail=False)

    _fail_reconnect(mqtt, client, ConnectionRefusedError(111, "Connection refused"))
    _fail_reconnect(mqtt, client, ConnectionRefusedError(111, "Connection refused"))
    _fail_reconnect(mqtt, client, TimeoutError("timed out"))

    assert caplog.text.count("Connection refused") == 1
    assert "timed out" in caplog.text


def test_failed_reconnects_remind_that_it_is_still_retrying(
    static_config,
    caplog,
    monkeypatch,
):
    """A long outage logs a reminder, so it is clear it is still retrying."""
    from redreactor.components.mqtt import mqtt as mqtt_module

    mqtt, client = _make_mqtt(static_config, exit_on_fail=False)
    now = [1000.0]
    monkeypatch.setattr(mqtt_module.time, "monotonic", lambda: now[0])

    _fail_reconnect(mqtt, client, ConnectionRefusedError(111, "Connection refused"))
    now[0] += mqtt_module.CONNECT_FAILURE_LOG_INTERVAL - 1
    _fail_reconnect(mqtt, client, ConnectionRefusedError(111, "Connection refused"))
    assert "Still unable" not in caplog.text

    now[0] += 1
    _fail_reconnect(mqtt, client, ConnectionRefusedError(111, "Connection refused"))
    assert "Still unable to connect to the MQTT Broker after 3 attempts" in caplog.text


def _certificate_error(verify_code, verify_message):
    error = ssl.SSLCertVerificationError(1, "certificate verify failed")
    error.verify_code = verify_code
    error.verify_message = verify_message
    return error


def test_hostname_mismatch_is_explained(static_config, caplog):
    """A certificate for another hostname says so, and how to fix it."""
    mqtt, client = _make_mqtt(static_config, exit_on_fail=False)
    client.connect.side_effect = _certificate_error(
        62,
        "Hostname mismatch, certificate is not valid for 'core-mosquitto'.",
    )

    mqtt.connect("core-mosquitto", 8883, 60)

    assert (
        "the broker's TLS certificate is not valid for the hostname "
        "'core-mosquitto'" in caplog.text
    )
    assert "mqtt.tls.insecure" in caplog.text


def test_unknown_certificate_authority_is_explained(static_config, caplog):
    """A certificate that can't be verified points at ca_certs."""
    mqtt, client = _make_mqtt(static_config, exit_on_fail=False)
    client.connect.side_effect = _certificate_error(18, "self-signed certificate")

    mqtt.connect("core-mosquitto", 8883, 60)

    assert "could not be verified: self-signed certificate. Set" in caplog.text
    assert "mqtt.tls.ca_certs" in caplog.text


def test_tls_on_a_plain_port_is_explained(static_config, caplog):
    """A broker that drops the TLS handshake hints at the wrong port."""
    mqtt, client = _make_mqtt(static_config, exit_on_fail=False)
    client.connect.side_effect = ssl.SSLEOFError(
        8,
        "EOF occurred in violation of protocol",
    )

    mqtt.connect("core-mosquitto", 1883, 60)

    assert "check that the port is the broker's TLS port" in caplog.text


def test_listener_error_does_not_stop_the_mqtt_loop(static_config):
    """An exception in one message listener doesn't escape the paho callback."""
    from redreactor.components.mqtt import MQTT

    mqtt, client = _make_mqtt(static_config)
    later = MagicMock()
    MQTT.event.on("on_message", MagicMock(side_effect=RecursionError()))
    MQTT.event.on("on_message", later)
    message = MagicMock()
    message.payload = b"1"

    mqtt._mqtt_on_message(client, None, message)

    later.assert_called_once()
