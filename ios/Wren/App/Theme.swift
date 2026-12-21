import SwiftUI

/// The "Night watch" look: dark, calm, readable half-asleep.
enum Theme {
    static let bg = Color(hex: 0x071216)
    static let card = Color(hex: 0x0E2128)
    static let raised = Color(hex: 0x122830)
    static let pressed = Color(hex: 0x1F3A43)
    static let line = Color(hex: 0x1B343C)
    static let text = Color(hex: 0xEAF4F5)
    static let soft = Color(hex: 0xBFD3D8)
    static let muted = Color(hex: 0x9FB6BC)
    static let dim = Color(hex: 0x3F6F7A)
    static let teal = Color(hex: 0x7FD3DC)
    static let green = Color(hex: 0x47C98B)
    static let amber = Color(hex: 0xF2C14E)
    static let alertBg = Color(hex: 0x3A1512)
    static let alertRaised = Color(hex: 0x5A241F)
    static let alertLine = Color(hex: 0xFF8A7A)
    static let alertText = Color(hex: 0xFFD2CB)
    static let yellow = Color(hex: 0xFFD666)
    static let selectionBg = Color(hex: 0x2A2410)
}

extension Color {
    init(hex: UInt32) {
        self.init(.sRGB,
                  red: Double((hex >> 16) & 0xFF) / 255,
                  green: Double((hex >> 8) & 0xFF) / 255,
                  blue: Double(hex & 0xFF) / 255,
                  opacity: 1)
    }
}

/// Round 44-point icon button used in screen headers.
struct CircleButton: View {
    let systemImage: String
    let label: String
    var action: () -> Void

    var body: some View {
        Button(action: action) {
            Image(systemName: systemImage)
                .font(.system(size: 17, weight: .semibold))
                .foregroundStyle(Theme.text)
                .frame(width: 44, height: 44)
                .background(Theme.raised, in: Circle())
        }
        .accessibilityLabel(label)
    }
}

/// Small dot + capitals status label ("LISTENING").
struct StatusBadge: View {
    let text: String
    let color: Color
    var textColor: Color = Theme.muted

    var body: some View {
        HStack(spacing: 7) {
            Circle().fill(color).frame(width: 9, height: 9)
            Text(text).font(.system(size: 13, weight: .bold)).kerning(0.6).foregroundStyle(textColor)
        }
    }
}

/// A row of rounded bars; `values` are 0...1.
struct LevelBars: View {
    let values: [Double]
    var color: Color
    var height: CGFloat

    var body: some View {
        HStack(alignment: .center, spacing: 0) {
            ForEach(Array(values.enumerated()), id: \.offset) { item in
                Capsule()
                    .fill(color)
                    .frame(width: 6, height: max(6, CGFloat(item.element) * height))
                    .frame(maxWidth: .infinity)
            }
        }
        .frame(height: height)
        .accessibilityHidden(true)
    }
}

/// Filled capsule button.
struct PillStyle: ButtonStyle {
    var fill: Color = Theme.raised
    var foreground: Color = Theme.text
    var height: CGFloat = 52

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 16, weight: .semibold))
            .foregroundStyle(foreground)
            .frame(maxWidth: .infinity, minHeight: height)
            .background(fill, in: Capsule())
            .opacity(configuration.isPressed ? 0.7 : 1)
    }
}

/// Lays chips out left to right, wrapping to new lines.
struct FlowLayout: Layout {
    var spacing: CGFloat = 8

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let maxWidth = proposal.width ?? .infinity
        var x: CGFloat = 0, y: CGFloat = 0, rowHeight: CGFloat = 0, widest: CGFloat = 0
        for view in subviews {
            let size = view.sizeThatFits(.unspecified)
            if x > 0, x + size.width > maxWidth {
                x = 0
                y += rowHeight + spacing
                rowHeight = 0
            }
            x += size.width + spacing
            widest = max(widest, x - spacing)
            rowHeight = max(rowHeight, size.height)
        }
        return CGSize(width: maxWidth.isFinite ? maxWidth : widest, height: y + rowHeight)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        var x: CGFloat = 0, y: CGFloat = 0, rowHeight: CGFloat = 0
        for view in subviews {
            let size = view.sizeThatFits(.unspecified)
            if x > 0, x + size.width > bounds.width {
                x = 0
                y += rowHeight + spacing
                rowHeight = 0
            }
            view.place(at: CGPoint(x: bounds.minX + x, y: bounds.minY + y), proposal: ProposedViewSize(size))
            x += size.width + spacing
            rowHeight = max(rowHeight, size.height)
        }
    }
}

/// Section label in capitals above a card.
struct SectionLabel: View {
    let text: String
    var body: some View {
        Text(text).font(.system(size: 13, weight: .bold)).kerning(0.6)
            .foregroundStyle(Theme.muted)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 6)
    }
}

enum TimeText {
    /// "42 s", "1 min 4 s", "38 min"
    static func duration(_ seconds: Double) -> String {
        let s = Int(seconds.rounded())
        if s < 60 { return "\(s) s" }
        if s < 600 { return s % 60 == 0 ? "\(s / 60) min" : "\(s / 60) min \(s % 60) s" }
        return "\(s / 60) min"
    }

    /// "0:42"
    static func clock(_ seconds: Double) -> String {
        let s = max(0, Int(seconds))
        return String(format: "%d:%02d", s / 60, s % 60)
    }

    static func time(_ ts: Double) -> String {
        Date(timeIntervalSince1970: ts).formatted(date: .omitted, time: .shortened).lowercased()
    }
}
