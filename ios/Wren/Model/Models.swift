import Foundation
import SwiftUI

// Data shapes returned by the hub. Field names are snake_case on the wire and
// converted automatically (see HubClient.decoder).

struct HubInfo: Codable, Equatable {
    var id: String
    var name: String
    var version: String
    var claimed: Bool
    var remoteUrl: String?
    var classes: [String]
    var hostname: String?
}

struct User: Codable, Equatable, Identifiable {
    var id: Int
    var email: String
    var name: String
    var role: String
    var timezone: String
    var isOwner: Bool { role == "owner" }
}

struct LoginResponse: Codable {
    var token: String
    var user: User
    var hub: HubInfo
}

/// A sound happening in a room right now.
struct ActiveSound: Codable, Equatable {
    var eventId: Int
    var cls: String
    var startTs: Double
    var alerted: Bool
    var wouldAlert: Bool
}

struct LastSound: Codable, Equatable {
    var cls: String
    var startTs: Double
    var endTs: Double
    var alerted: Bool
}

struct Room: Codable, Identifiable, Equatable {
    var id: Int
    var name: String
    var shadowMode: Bool
    var alertClasses: [String]
    var sensitivity: Double
    var modelVersion: Int
    var hasBaseline: Bool
    var baselineAt: Double?
    var online: Bool
    var nodes: [String]
    var unreviewed: Int
    var novelty: Double?            // dB above the sound machine right now
    var active: ActiveSound?
    var lastEvent: LastSound?
    var recent: [Double]?           // last ~27 seconds of novelty, oldest first
    var health: String?             // ok | no_monitor | offline | silent (hubs before 2.0.7 send none)
    var healthSince: Double?
    var machineOn: Bool?            // sound machine running (nil = the hub cannot tell yet)
    var onlyAsleep: Bool?           // alert only while the machine runs (nil = hub before 2.0.25)
    var alertsPaused: Bool?         // that setting is holding alerts back right now

    /// What to say when nothing is going on in the room.
    var quietText: String {
        switch machineOn {
        case true?: return "Only the sound machine"
        case false?: return alertsPaused == true ? "Sound machine is off, alerts paused" : "Sound machine is off"
        case nil: return "Nothing above the background"
        }
    }

    /// The monitor is connected but its microphone is delivering nothing.
    var micSilent: Bool { health == "silent" }
    /// Nobody is listening to this room right now, whatever the reason.
    var deaf: Bool { !nodes.isEmpty && (!online || micSilent) }

    /// True when the sound in progress is one this room alerts on.
    var needsAttention: Bool {
        guard let a = active else { return false }
        return alertClasses.contains(a.cls) && (a.alerted || a.wouldAlert)
    }
}

struct MonitorNode: Codable, Identifiable, Equatable {
    var id: String
    var roomId: Int?
    var fwVersion: String
    var ip: String
    var rssi: Int
    var lastSeen: Double
    var online: Bool
    var micsOk: Int?                // microphones delivering sound (nil = an older monitor)
    var micsFitted: Int?            // microphones it has

    /// Worth showing only when there are two, or when one has stopped.
    var micText: String? {
        guard let ok = micsOk, let fitted = micsFitted, fitted > 0 else { return nil }
        if ok < fitted { return "\(ok) of \(fitted) mics working" }
        return fitted > 1 ? "\(fitted) mics" : nil
    }
    var micDown: Bool { online && (micsOk ?? 0) < (micsFitted ?? 0) }
}

struct TracePoint: Codable, Identifiable {
    var ts: Double
    var dbfs: Double
    var novelty: Double
    var cls: String?
    var p: Double?
    var id: Double { ts }
    var date: Date { Date(timeIntervalSince1970: ts) }
}

struct SoundEvent: Codable, Identifiable, Equatable {
    var id: Int
    var roomId: Int
    var startTs: Double
    var endTs: Double
    var cls: String
    var confidence: Double
    var probs: [String: Double]
    var peakDbfs: Double
    var peakNovelty: Double
    var wouldAlert: Bool
    var alerted: Bool
    var suppressed: String?
    var reviewedCorrect: Bool?
    var flagged: Bool?
    /// What a person tagged this sound as, if anyone has. Absent on older hubs.
    var labelCls: String?
    /// Quieter than the room's "hide below" level and not a kind that matters. Absent on older hubs.
    var quiet: Bool?
    /// Was the sound machine running? nil = not known.
    var machineOn: Bool?
    /// The class to show: a person's tag wins over the hub's guess.
    var shownCls: String { labelCls ?? cls }
    /// Untagged, and either it alerted (or would have), someone flagged it, or
    /// the guess is a kind that can alert. These are listed ahead of everything else.
    /// Sounds from when the sound machine was off (nobody asleep) wait below,
    /// unless they alerted or were flagged.
    var needsEarFirst: Bool {
        reviewedCorrect == nil && labelCls == nil
            && (machineOn != false || alerted || flagged == true)
            && (wouldAlert || alerted || flagged == true || ["cry", "scream", "calling"].contains(cls))
    }
    var start: Date { Date(timeIntervalSince1970: startTs) }
    var end: Date { Date(timeIntervalSince1970: endTs) }
    var duration: Double { endTs - startTs }
}

/// How loud each kind of tagged sound has been in a room, and the room's two loudness settings.
struct RoomLevels: Codable {
    struct Kind: Codable, Identifiable {
        var cls: String
        var count: Int
        var quietest: Double
        var typical: Double
        var loudest: Double
        var id: String { cls }
    }
    struct Suggestion: Codable {
        var ready: Bool
        var tags: Int
        var nights: Int
        var needTags: Int
        var needNights: Int
        var quietest: Double?
        var safeDb: Double?
    }
    var kinds: [Kind]
    var suggestion: Suggestion
    var triggerDb: Double
    var hideBelowDb: Double
    var defaultTriggerDb: Double
}

/// How an outside AI's blind answers compare with the family's tags.
struct SecondEarMarks: Codable {
    struct Kind: Codable {
        var clips: Int
        var same: Int
    }
    var clips: Int
    var same: Int
    var alertCaught: Int
    var alertMissed: Int
    var alertFalse: Int
    var kinds: [String: Kind]
}

struct SecondEarStatus: Codable {
    var hasKey: Bool
    var running: Bool
    var waiting: Int
    var cost: Double
    var model: String
    var message: String?
    var result: SecondEarMarks?
    var disagreements: [Disagreement]?
}

/// A tag the outside AI heard differently, waiting for a second listen.
struct Disagreement: Codable, Identifiable {
    var id: Int
    var room: String
    var startTs: Double
    var cls: String
    var earCls: String
    var heard: String
}

/// Reply to answering several sounds at once.
struct AnswerManyResponse: Codable {
    var events: [SoundEvent]
    var unreviewed: Int
}

/// Reply to waving off the review backlog.
struct ReviewClearResponse: Codable {
    var unreviewed: Int
}

struct SoundLabel: Codable, Identifiable, Equatable {
    var id: Int
    var roomId: Int
    var startTs: Double
    var endTs: Double
    var cls: String
    var eventId: Int?
    var createdAt: Double
    var start: Date { Date(timeIntervalSince1970: startTs) }
    var end: Date { Date(timeIntervalSince1970: endTs) }
}

struct Timeline: Codable {
    var step: Int
    var points: [TracePoint]
    var events: [SoundEvent]
    var labels: [SoundLabel]
}

struct Schedule: Codable, Equatable, Hashable {
    var days: [Int]        // Monday = 0
    var start: String      // "19:00"
    var end: String        // "07:00"
}

struct AlertPrefs: Codable, Equatable {
    var enabled: Bool
    var sensitivity: Double?
    var minDurationS: Int
    var tone: String
    var critical: Bool
    var schedules: [Schedule]
    var realertMinutes: Int
    var snoozeUntil: Double
    /// Per sound type: does it alert me, and during which hours. Hubs before 2.0.8 send none.
    var classRules: [String: ClassRule]?
}

struct ClassRule: Codable, Equatable {
    var enabled: Bool
    var start: String?     // "19:00"; nil with `end` nil means all day
    var end: String?
    /// Seconds of this sound, within about a minute, before it alerts.
    /// nil = the room's "Alert after" time (or an older hub).
    var seconds: Int?
}

struct ModelMetrics: Codable, Equatable {
    var nights: Int?
    var windows: Int?
    var accuracy: Double?
    var alertRecall: Double?
    var alertPrecision: Double?
    var note: String?
}

struct ModelInfo: Codable, Equatable {
    var version: Int
    var trainedAt: Double?
    var metrics: ModelMetrics?
    var labels: [String: Int]
    var labelsNeeded: Int
    var reviewed: Int
    var reviewedCorrect: Int
}

struct SystemInfo: Codable, Equatable {
    var id: String
    var name: String
    var version: String
    var remoteUrl: String?
    var diskFreeGb: Double
    var diskTotalGb: Double
    var pushConfigured: Bool
    var modelReady: Bool
    var audioRetentionHours: Int
    var startedAt: Double?
    var firmwareVersion: String?
}

struct Invite: Codable { var code: String }
struct OKResponse: Codable { var ok: Bool? }
struct DiagnosticsResponse: Codable { var text: String }
struct MySettings: Codable { var healthAlertMinutes: Int }
struct TestPushResponse: Codable { var sent: Int }
struct ReviewResponse: Codable { var event: SoundEvent; var label: SoundLabel }
struct TrainResponse: Codable { var version: Int; var accuracy: Double?; var note: String? }

/// How each kind of sound is named and coloured across the app.
enum SoundClass {
    static let all = ["cry", "scream", "calling", "whimper", "talking", "moan", "breathing", "snore", "cough", "background", "other"]

    static func title(_ cls: String) -> String {
        switch cls {
        case "cry": return "Cry"
        case "scream": return "Scream"
        case "calling": return "Calling out"
        case "whimper": return "Whimper"
        case "talking": return "Talking"
        case "moan": return "Moan"
        case "breathing": return "Breathing"
        case "snore": return "Snore"
        case "cough": return "Cough"
        case "background": return "Sound machine"
        default: return "Other"
        }
    }

    static func color(_ cls: String) -> Color {
        switch cls {
        case "cry": return Color(hex: 0xFF8A7A)
        case "scream": return Color(hex: 0xFF6FA3)
        case "calling": return Color(hex: 0xFFA94D)
        case "whimper": return Color(hex: 0xF2C14E)
        case "talking": return Color(hex: 0x7FB2FF)
        case "moan": return Color(hex: 0xC39BFF)
        case "breathing": return Color(hex: 0x6FD6C8)
        case "snore": return Color(hex: 0x9AA2FF)
        case "cough": return Color(hex: 0xD2A679)
        case "background": return Color(hex: 0x7C8E94)
        default: return Color(hex: 0x9FB6BC)
        }
    }

    /// "Crying", "Snoring": the word for a sound in progress.
    static func gerund(_ cls: String) -> String {
        switch cls {
        case "cry": return "Crying"
        case "scream": return "Screaming"
        case "calling": return "Calling out"
        case "whimper": return "Whimpering"
        case "talking": return "Talking"
        case "moan": return "Moaning"
        case "breathing": return "Breathing"
        case "snore": return "Snoring"
        case "cough": return "Coughing"
        case "background": return "Sound machine"
        default: return "Noise"
        }
    }

    /// "Was this a cry?"
    static func question(_ cls: String) -> String {
        switch cls {
        case "cry": return "Was this a cry?"
        case "scream": return "Was this a scream?"
        case "whimper": return "Was this a whimper?"
        case "talking": return "Was this talking?"
        case "moan": return "Was this a moan?"
        case "breathing": return "Was this breathing?"
        case "snore": return "Was this snoring?"
        case "cough": return "Was this a cough?"
        case "background": return "Was this just the sound machine?"
        default: return "Was this something else?"
        }
    }

    static func symbol(_ cls: String) -> String {
        switch cls {
        case "cry", "scream": return "exclamationmark.bubble.fill"
        case "whimper", "moan": return "bubble.left.fill"
        case "talking": return "text.bubble.fill"
        case "snore", "breathing": return "zzz"
        case "cough": return "lungs.fill"
        case "background": return "waveform"
        default: return "questionmark.circle"
        }
    }
}

enum Tone {
    static let all = ["default", "chime", "bell", "pulse", "alarm"]
    static func title(_ t: String) -> String { t == "default" ? "iPhone default" : t.capitalized }
}
