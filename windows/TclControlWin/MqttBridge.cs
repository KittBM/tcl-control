using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using MQTTnet;
using MQTTnet.Client;
using MQTTnet.Protocol;

namespace TclControlWin;

/// <summary>
/// Bridges soundbar state/commands to MQTT so Home Assistant can discover and control the device
/// via MQTT Discovery — no custom HA component needed. Publishes discovery configs (retained) and
/// state values under AppSettings.MqttBaseTopic, subscribes to the command topics and re-raises
/// them as <see cref="CommandReceived"/>; MainWindow forwards those to TclSoundbarBle.SendCommand.
/// Deliberately touches no UI thread — callers wire StateChanged/Log themselves.
/// </summary>
public sealed class TclMqttBridge : IDisposable
{
    /// <summary>Forwarded command from HA: (attrId, value) — feed straight into TclSoundbarBle.SendCommand.</summary>
    public event Action<int, int>? CommandReceived;
    /// <summary>One-line broker status for the UI (called from a background thread).</summary>
    public event Action<string>? StateChanged;
    public event Action<string>? Log;

    public const string AvailabilityOnline = "online";
    public const string AvailabilityOffline = "offline";

    private const int RetrySeconds = 5;

    private static readonly string[] SourceOptions = { "hdmi", "optical", "aux" };
    private static readonly string[] ModeOptions = { "music", "voice", "movie" };

    private readonly AppSettings _settings;
    private IMqttClient? _client;
    private MqttClientOptions? _options;
    private CancellationTokenSource? _loopCts;
    private bool _bleConnected;
    private bool _announced;
    // Last retained payload per state topic, republished after a broker (re)connect since HA reads
    // retained states on startup too — keeps both sides in sync even if the broker restarts.
    private readonly Dictionary<string, string> _lastStates = new();

    public TclMqttBridge(AppSettings settings) => _settings = settings;

    private string Base => string.IsNullOrWhiteSpace(_settings.MqttBaseTopic)
        ? "tcl_s45h"
        : _settings.MqttBaseTopic.Trim();

    public void Start()
    {
        if (_client != null) return;

        var factory = new MqttFactory();
        _client = factory.CreateMqttClient();
        _client.ApplicationMessageReceivedAsync += OnMessageReceivedAsync;

        var builder = new MqttClientOptionsBuilder()
            .WithTcpServer(_settings.MqttHost, _settings.MqttPort)
            .WithCleanSession(true)
            // LWT: the broker flips this retained topic to offline if the app dies without a
            // clean disconnect, so HA marks the entities unavailable on its own.
            .WithWillTopic($"{Base}/availability")
            .WithWillPayload(AvailabilityOffline)
            .WithWillRetain(true);

        if (!string.IsNullOrEmpty(_settings.MqttUsername))
        {
            builder.WithCredentials(_settings.MqttUsername, _settings.MqttPassword ?? "");
        }

        _options = builder.Build();

        _loopCts = new CancellationTokenSource();
        _ = ConnectLoopAsync(_loopCts.Token);
    }

    /// <summary>
    /// Simple polling reconnect loop — retries every <see cref="RetrySeconds"/> while disconnected and
    /// announces (discovery + availability + retained states) once per connection. No event-driven
    /// re-entry, so a flaky broker just falls through to the next tick.
    /// </summary>
    private async Task ConnectLoopAsync(CancellationToken token)
    {
        while (!token.IsCancellationRequested)
        {
            var client = _client;
            if (client == null) break;

            if (!client.IsConnected)
            {
                _announced = false;
                try
                {
                    StateChanged?.Invoke("MQTT: connecting...");
                    using var timeoutCts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
                    await client.ConnectAsync(_options!, timeoutCts.Token);
                }
                catch (OperationCanceledException) when (!token.IsCancellationRequested)
                {
                    StateChanged?.Invoke("MQTT: connect timeout — retrying");
                }
                catch (Exception ex)
                {
                    StateChanged?.Invoke($"MQTT: connect failed ({ShortMessage(ex)}) — retrying");
                }
            }

            if (client.IsConnected && !_announced)
            {
                _announced = true;
                StateChanged?.Invoke("MQTT: connected");
                try
                {
                    await OnConnectedAsync();
                    Log?.Invoke("MQTT: published discovery + availability");
                }
                catch (Exception ex)
                {
                    Log?.Invoke($"MQTT announce failed: {ShortMessage(ex)}");
                    _announced = false;
                }
            }

            try { await Task.Delay(TimeSpan.FromSeconds(RetrySeconds), token); }
            catch (OperationCanceledException) { break; }
        }
    }

    private async Task OnConnectedAsync()
    {
        var client = _client!;
        await client.SubscribeAsync($"{Base}/+/set", MqttQualityOfServiceLevel.AtLeastOnce);

        foreach (var (topic, payload) in BuildDiscoveryMessages())
        {
            await PublishAsync(topic, payload, retain: true);
        }

        await PublishAsync($"{Base}/availability", AvailabilityOnline, retain: true);
        foreach (var (topic, payload) in _lastStates)
        {
            await PublishAsync(topic, payload, retain: true);
        }
    }

    private IEnumerable<(string Topic, string Payload)> BuildDiscoveryMessages()
    {
        // Two availability topics with mode "all": the app being alive (broker LWT on availability)
        // AND the BLE link being up (ble_state) — HA only then shows the entities as available.
        var availability = new object[]
        {
            new Dictionary<string, object> { ["topic"] = $"{Base}/availability" },
            new Dictionary<string, object> { ["topic"] = $"{Base}/ble_state" }
        };
        var device = new Dictionary<string, object>
        {
            ["identifiers"] = new[] { Base },
            ["name"] = "TCL S45H Soundbar",
            ["manufacturer"] = "TCL",
            ["model"] = "S45H"
        };

        (string Component, string ObjectId, string Name, Dictionary<string, object> Extra)[] entities =
        {
            ("number", "volume", "Volume", new Dictionary<string, object> { ["min"] = 0, ["max"] = Math.Max(_settings.VolumeMax, 1) }),
            ("number", "bass", "Bass", new Dictionary<string, object> { ["min"] = -6, ["max"] = 6 }),
            ("number", "treble", "Treble", new Dictionary<string, object> { ["min"] = -6, ["max"] = 6 }),
            ("switch", "mute", "Mute", new Dictionary<string, object>()),
            ("switch", "atmos", "Dolby Atmos / DTS:X", new Dictionary<string, object>()),
            ("select", "source", "Source", new Dictionary<string, object> { ["options"] = SourceOptions }),
            ("select", "sound_mode", "Sound Mode", new Dictionary<string, object> { ["options"] = ModeOptions }),
        };

        foreach (var (component, objectId, name, extra) in entities)
        {
            var payload = new Dictionary<string, object>
            {
                ["name"] = name,
                ["unique_id"] = $"{Base}_{objectId}",
                ["state_topic"] = $"{Base}/{objectId}/state",
                ["command_topic"] = $"{Base}/{objectId}/set",
                ["availability"] = availability,
                ["availability_mode"] = "all",
                ["device"] = device
            };
            foreach (var kv in extra) payload[kv.Key] = kv.Value;

            yield return ($"homeassistant/{component}/{Base}/{objectId}/config", JsonSerializer.Serialize(payload));
        }
    }

    private Task OnMessageReceivedAsync(MqttApplicationMessageReceivedEventArgs e)
    {
        var topic = e.ApplicationMessage.Topic;
        if (!topic.StartsWith(Base + "/", StringComparison.Ordinal) || !topic.EndsWith("/set", StringComparison.Ordinal))
        {
            return Task.CompletedTask;
        }

        var objectId = topic[(Base.Length + 1)..^4]; // strip "<base>/" prefix and "/set" suffix
        var payload = e.ApplicationMessage.ConvertPayloadToString()?.Trim();

        if (!TryMapCommand(objectId, payload, out var attrId, out var value))
        {
            Log?.Invoke($"MQTT: unhandled command {topic} = {payload ?? "<null>"}");
            return Task.CompletedTask;
        }

        CommandReceived?.Invoke(attrId, value);
        return Task.CompletedTask;
    }

    private bool TryMapCommand(string objectId, string? payload, out int attrId, out int value)
    {
        attrId = 0;
        value = 0;
        if (payload == null) return false;

        switch (objectId)
        {
            case "volume" when int.TryParse(payload, out var v):
                attrId = TclProtocol.Attr.Volume;
                value = Math.Clamp(v, 0, Math.Max(_settings.VolumeMax, 1));
                return true;
            case "bass" when int.TryParse(payload, out var b):
                attrId = TclProtocol.Attr.Bass;
                value = Math.Clamp(b, -6, 6);
                return true;
            case "treble" when int.TryParse(payload, out var t):
                attrId = TclProtocol.Attr.Treble;
                value = Math.Clamp(t, -6, 6);
                return true;
            case "mute" when TryMapOnOff(payload) is { } onOff:
                attrId = TclProtocol.Attr.Mute;
                value = onOff ? 1 : 0;
                return true;
            case "atmos" when TryMapOnOff(payload) is { } onOff:
                attrId = TclProtocol.Attr.AtmosDts;
                value = onOff ? 1 : 0;
                return true;
            case "source" when TryMapOption(payload, SourceOptions) is { } idx:
                attrId = TclProtocol.Attr.Source;
                value = idx + 1;
                return true;
            case "sound_mode" when TryMapOption(payload, ModeOptions) is { } idx:
                attrId = TclProtocol.Attr.SoundMode;
                value = idx + 1;
                return true;
            default:
                return false;
        }
    }

    private static bool? TryMapOnOff(string payload) => payload.ToLowerInvariant() switch
    {
        "on" or "1" or "true" => true,
        "off" or "0" or "false" => false,
        _ => null
    };

    private static int? TryMapOption(string payload, string[] options)
    {
        for (var i = 0; i < options.Length; i++)
        {
            if (options[i].Equals(payload, StringComparison.OrdinalIgnoreCase)) return i;
        }
        return null;
    }

    /// <summary>Publishes a status echo from the soundbar to the matching HA entity's state topic.</summary>
    public void PublishStatus(TclProtocol.Incoming status)
    {
        var (objectId, payload) = status.SetAttrId switch
        {
            TclProtocol.Attr.Volume => ("volume", status.Value.ToString()),
            TclProtocol.Attr.Bass => ("bass", status.Value.ToString()),
            TclProtocol.Attr.Treble => ("treble", status.Value.ToString()),
            TclProtocol.Attr.Mute => ("mute", status.Value == 1 ? "ON" : "OFF"),
            TclProtocol.Attr.AtmosDts => ("atmos", status.Value == 1 ? "ON" : "OFF"),
            TclProtocol.Attr.Source => OptionState(status.Value, SourceOptions),
            TclProtocol.Attr.SoundMode => OptionState(status.Value, ModeOptions),
            _ => default
        };

        if (objectId == null) return;
        PublishRetained($"{Base}/{objectId}/state", payload);
    }

    /// <summary>Mirrors the BLE connection state to HA so entities go unavailable when the link drops.</summary>
    public void PublishConnectionState(bool connected)
    {
        _bleConnected = connected;
        PublishRetained($"{Base}/ble_state", connected ? AvailabilityOnline : AvailabilityOffline);
    }

    private static (string?, string) OptionState(int value, string[] options)
        => value >= 1 && value <= options.Length ? (options[value - 1], options[value - 1]) : (null, "");

    private void PublishRetained(string topic, string payload)
    {
        _lastStates[topic] = payload;
        if (_client is { IsConnected: true })
        {
            _ = PublishAsync(topic, payload, retain: true);
        }
    }

    private async Task PublishAsync(string topic, string payload, bool retain = false)
    {
        try
        {
            await _client!.PublishStringAsync(topic, payload, MqttQualityOfServiceLevel.AtMostOnce, retain);
        }
        catch (Exception ex)
        {
            Log?.Invoke($"MQTT publish {topic} failed: {ShortMessage(ex)}");
        }
    }

    public void Dispose()
    {
        _loopCts?.Cancel();
        var client = Interlocked.Exchange(ref _client, null);
        if (client == null) return;

        // Best-effort clean exit: publish offline before disconnecting, because a clean MQTT
        // disconnect does NOT trigger the LWT and would otherwise leave a stale retained "online".
        // If the process dies before this completes, the LWT covers it instead.
        _ = Task.Run(async () =>
        {
            try
            {
                await client.PublishStringAsync($"{Base}/availability", AvailabilityOffline, retain: true);
                await client.DisconnectAsync();
            }
            catch
            {
                // broker unreachable — the LWT takes over
            }
            client.Dispose();
        });
    }

    private static string ShortMessage(Exception ex)
        => ex.InnerException != null ? $"{ex.InnerException.Message}" : ex.Message;
}
