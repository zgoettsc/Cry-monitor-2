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

struct Room: Codable, Identifiable, Equatable, Hashable {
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
}

struct MonitorNode: Codable, Identifiable, Equatable {
    var id: String
    var roomId: Int?
    var fwVersion: String
    var ip: String
    var rssi: Int
    var lastSeen: Double
    var online: Bool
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
    var start: Date { Date(timeIntervalSince1970: startTs) }
    var end: Date { Date(timeIntervalSince1970: endTs) }
    var duration: Double { endTs - startTs }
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
    var firmwareVersion: String?
}

struct Invite: Codable { var code: String }
struct OKResponse: Codable { var ok: Bool? }
struct TestPushResponse: Codable { var sent: Int }
struct ReviewResponse: Codable { var event: SoundEvent; var label: SoundLabel }
struct TrainResponse: Codable { var version: Int; var accuracy: Double?; var note: String? }

/// How each kind of sound is named and coloured across the app.
enum SoundClass {
    static let all = ["cry", "scream", "whimper", "talking", "moan", "breathing", "snore", "cough", "background", "other"]

    static func title(_ cls: String) -> String {
        switch cls {
        case "cry": return "Cry"
        case "scream": return "Scream"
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
        case "cry": return .red
        case "scream": return .pink
        case "whimper": return .orange
        case "talking": return .blue
        case "moan": return .purple
        case "breathing": return .teal
        case "snore": return .indigo
        case "cough": return .brown
        case "background": return .gray
        default: return .secondary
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
