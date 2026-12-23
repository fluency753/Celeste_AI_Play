using System;
using System.ComponentModel;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text.Json;

namespace CelesteAI.Bridge;

internal static class RecordingClockMaintenance {
    private const uint InsufficientBuffer = 122;
    private const int Ipv4OwnerPidListeners = 3;
    private const int RowBytes = 6 * sizeof(int); // MIB_TCPROW_OWNER_PID

    [DllImport("iphlpapi.dll", ExactSpelling = true)]
    private static extern uint GetExtendedTcpTable(IntPtr table, ref int size, int order,
        int family, int tableClass, int reserved);

    internal static void Rebind(int current, int target, string closedCapture) {
        RequireWindows();
        if (ClockServer.LockstepRequested)
            throw new InvalidOperationException("stop the private OBS capture before moving its clock");
        // Disconnection alone does not stop an encoder. The maintenance client
        // verifies that this capture's files have no writer and holds them closed.
        if (ClockServer.PluginStatus is { } status) {
            using var plugin = JsonDocument.Parse(status);
            bool activeCapture = plugin.RootElement.TryGetProperty("recording", out var recording) && recording.ValueKind == JsonValueKind.True ||
                plugin.RootElement.TryGetProperty("state", out var state) && state.ValueKind == JsonValueKind.String &&
                state.GetString() is "starting" or "recording" or "finishing";
            if (activeCapture && (ClockServer.Connected || !SameCapture(CaptureDirectory(plugin.RootElement), closedCapture)))
                throw new InvalidOperationException("stop the private OBS capture before moving its clock");
        }

        if (!Path.IsPathFullyQualified(closedCapture))
            throw new InvalidOperationException("an absolute path to the previous capture is required");
        using var oldVideo = File.Open(Path.Combine(closedCapture, "video.mkv"), FileMode.Open, FileAccess.Read, FileShare.Read);
        using var oldAudio = OpenExistingMedia(closedCapture, "audio.wav");
        using var oldPureAudio = OpenExistingMedia(closedCapture, "audio_play.wav");
        using var oldFrames = OpenExistingMedia(closedCapture, "frames.csv");
        using var oldSegments = OpenExistingMedia(closedCapture, "segments.csv");
        using var oldMovie = OpenExistingMedia(closedCapture, "gameplay.mp4");
        using var oldPureMovie = OpenExistingMedia(closedCapture, "gameplay_pure.mp4");
        using var oldSalvage = OpenExistingMedia(closedCapture, "gameplay.salvage.mp4");
        using var oldVideoLog = OpenExistingMedia(closedCapture, "ffmpeg_video.log");
        using var oldMuxLog = OpenExistingMedia(closedCapture, "ffmpeg_mux.log");
        using (var probe = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp)) {
            probe.ExclusiveAddressUse = true;
            probe.Bind(new IPEndPoint(IPAddress.Loopback, target));
        }
        ClockServer.Stop();
        ClockServer.PluginStatus = null;
        try {
            ClockServer.Start(target);
            RequireOwnListener(target);
        } catch (Exception changeError) {
            ClockServer.Stop();
            try {
                ClockServer.Start(current);
                RequireOwnListener(current);
            } catch (Exception rollbackError) {
                throw new InvalidOperationException(
                    $"could not move clock to {target} or restore {current}: {changeError.Message}; {rollbackError.Message}",
                    new AggregateException(changeError, rollbackError));
            }
            throw;
        }
    }

    private static FileStream? OpenExistingMedia(string capture, string name) {
        try {
            return File.Open(Path.Combine(capture, name), FileMode.Open, FileAccess.Read, FileShare.Read);
        } catch (FileNotFoundException) {
            return null;
        }
    }

    internal static void RequireCapture(string? recordedDirectory, string closedCapture) {
        if (!SameCapture(recordedDirectory, closedCapture))
            throw new InvalidOperationException("the previous capture does not match the game's retained recording");
    }

    private static string? CaptureDirectory(JsonElement status) =>
        status.TryGetProperty("dir", out var recorded) && recorded.ValueKind == JsonValueKind.String ?
            recorded.GetString() : null;

    private static bool SameCapture(string? directory, string closedCapture) =>
        directory != null && Path.IsPathFullyQualified(closedCapture) && Path.IsPathFullyQualified(directory) &&
        string.Equals(Path.TrimEndingDirectorySeparator(Path.GetFullPath(directory)),
            Path.TrimEndingDirectorySeparator(Path.GetFullPath(closedCapture)), StringComparison.OrdinalIgnoreCase);

    internal static void RequireOwnListener(int port) {
        RequireWindows();
        // Start can log a bind failure without throwing. Ask Windows who owns
        // the listener without opening a connection to an unrelated service.
        int size = 0;
        uint result = GetExtendedTcpTable(IntPtr.Zero, ref size, 0, (int)AddressFamily.InterNetwork, Ipv4OwnerPidListeners, 0);
        for (int attempt = 0; result == InsufficientBuffer && attempt < 4; attempt++) {
            IntPtr table = Marshal.AllocHGlobal(size);
            try {
                result = GetExtendedTcpTable(table, ref size, 0, (int)AddressFamily.InterNetwork, Ipv4OwnerPidListeners, 0);
                if (result != 0)
                    continue;
                int count = Marshal.ReadInt32(table);
                for (int i = 0; i < count; i++) {
                    int row = sizeof(int) + i * RowBytes;
                    int address = Marshal.ReadInt32(table, row + sizeof(int));
                    ushort localPort = (ushort)IPAddress.NetworkToHostOrder((short)Marshal.ReadInt32(table, row + 2 * sizeof(int)));
                    int pid = Marshal.ReadInt32(table, row + 5 * sizeof(int));
                    if (address == 0x0100007f && localPort == port && pid == Environment.ProcessId)
                        return;
                }
                break;
            } finally {
                Marshal.FreeHGlobal(table);
            }
        }
        if (result != 0)
            throw new Win32Exception((int)result);
        throw new InvalidOperationException($"the game's recording clock did not bind 127.0.0.1:{port}");
    }

    private static void RequireWindows() {
        if (!OperatingSystem.IsWindows())
            throw new PlatformNotSupportedException("recording clock maintenance requires Windows");
    }
}
