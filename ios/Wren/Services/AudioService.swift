import AVFoundation
import Foundation
import Observation

/// Plays clips from the hub and streams live room audio.
@Observable
final class AudioService: NSObject, AVAudioPlayerDelegate {
    static let shared = AudioService()

    var isPlayingClip = false
    var liveRoom: Int?
    var liveError: String?
    /// Recent loudness of the live stream, 0...1, oldest first (drives the big bars).
    var levels: [Float] = Array(repeating: 0, count: 25)

    private var player: AVAudioPlayer?
    private var engine: AVAudioEngine?
    private var node: AVAudioPlayerNode?
    private var socket: URLSessionWebSocketTask?
    private var peak: Float = 0
    private var packets = 0
    // Live audio arrives in 30 ms packets over WiFi, and some arrive late. Playing
    // each one the instant it lands leaves a gap whenever one is late, so hold a
    // short reserve first, and rebuild it if playback ever catches up with arrival.
    private let reservePackets = 10              // about a third of a second
    private let bufferLock = NSLock()
    private var waiting: [AVAudioPCMBuffer] = []
    private var buffering = true
    private var scheduled = 0
    private let format = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!

    private func activateSession() {
        let s = AVAudioSession.sharedInstance()
        try? s.setCategory(.playback, mode: .default, options: [])
        try? s.setActive(true)
    }

    // MARK: clips

    func playClip(room: Int, start: Double, end: Double) async throws {
        stopClip()
        let data = try await HubClient.shared.audio(room: room, start: start, end: end)
        activateSession()
        let p = try AVAudioPlayer(data: data)
        p.delegate = self
        player = p
        isPlayingClip = true
        p.play()
    }

    func stopClip() {
        player?.stop()
        player = nil
        isPlayingClip = false
    }

    func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        DispatchQueue.main.async { self.isPlayingClip = false }
    }

    // MARK: live listen

    func startLive(room: Int) async {
        stopLive()
        liveError = nil
        do {
            let url = try await HubClient.shared.liveURL(room: room)
            activateSession()
            let engine = AVAudioEngine()
            let node = AVAudioPlayerNode()
            engine.attach(node)
            engine.connect(node, to: engine.mainMixerNode, format: format)
            try engine.start()
            node.play()
            self.engine = engine
            self.node = node
            let task = URLSession.shared.webSocketTask(with: url)
            socket = task
            task.resume()
            liveRoom = room
            receive(task)
        } catch {
            liveError = error.localizedDescription
            stopLive()
        }
    }

    private func receive(_ task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            guard let self, self.socket === task else { return }
            switch result {
            case .success(.data(let data)):
                self.enqueue(data)
                self.receive(task)
            case .success:
                self.receive(task)
            case .failure(let error):
                DispatchQueue.main.async {
                    if self.liveRoom != nil { self.liveError = "Live audio stopped: \(error.localizedDescription)" }
                    self.stopLive()
                }
            }
        }
    }

    /// Raw 16-bit samples from the hub -> a float buffer the audio engine can play.
    private func enqueue(_ data: Data) {
        let count = data.count / 2
        guard count > 0, let node,
              let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(count)),
              let channel = buffer.floatChannelData?[0] else { return }
        buffer.frameLength = AVAudioFrameCount(count)
        data.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
            let samples = raw.bindMemory(to: Int16.self)
            var sum: Float = 0
            for i in 0..<count {
                let v = Float(Int16(littleEndian: samples[i])) / 32768.0
                channel[i] = v
                sum += v * v
            }
            peak = max(peak, (sum / Float(count)).squareRoot())
        }
        packets += 1
        if packets >= 5 {            // about 7 updates a second
            // Map quiet room noise to short bars and a loud cry to tall ones.
            let db = 20 * log10(max(peak, 0.0001))
            let level = min(1, max(0, (db + 55) / 45))
            peak = 0
            packets = 0
            DispatchQueue.main.async {
                self.levels.removeFirst()
                self.levels.append(level)
            }
        }
        bufferLock.lock()
        var toPlay: [AVAudioPCMBuffer] = []
        if buffering {
            waiting.append(buffer)
            if waiting.count >= reservePackets {
                toPlay = waiting
                waiting = []
                buffering = false
            }
        } else {
            toPlay = [buffer]
        }
        scheduled += toPlay.count
        bufferLock.unlock()
        for b in toPlay {
            node.scheduleBuffer(b) { [weak self] in
                guard let self else { return }
                self.bufferLock.lock()
                self.scheduled -= 1
                if self.scheduled <= 0 { self.scheduled = 0; self.buffering = true }   // ran dry: refill
                self.bufferLock.unlock()
            }
        }
    }

    func stopLive() {
        socket?.cancel(with: .goingAway, reason: nil)
        socket = nil
        node?.stop()
        engine?.stop()
        node = nil
        engine = nil
        liveRoom = nil
        bufferLock.lock()
        waiting = []; buffering = true; scheduled = 0
        bufferLock.unlock()
        levels = Array(repeating: 0, count: 25)
    }
}
