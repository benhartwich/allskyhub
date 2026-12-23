import SwiftUI
import WidgetKit

// Roadmap N6: the latest picture of one camera and a line about tonight on the home screen,
// clouds and tonight on the lock screen. lib/platform/sky_widget.dart chooses the camera.
@main
struct SkyWidget: Widget {
  private var families: [WidgetFamily] {
    var all: [WidgetFamily] = [.systemSmall, .systemMedium, .systemLarge]
    if #available(iOS 16.0, *) { all += [.accessoryCircular, .accessoryRectangular] }
    return all
  }

  var body: some WidgetConfiguration {
    StaticConfiguration(kind: "SkyWidget", provider: SkyProvider()) { SkyView(entry: $0) }
      .configurationDisplayName("allskyhub")
      .description(
        tr(
          "Das letzte Bild deiner Kamera, die Wolken und heute Nacht.",
          "Your camera’s latest picture, the clouds and tonight.")
      )
      .supportedFamilies(families)
      .contentMarginsDisabled()
  }
}

/// tokens.css, as in lib/design.dart
private enum Sky {
  static let bg = Color(red: 4 / 255, green: 6 / 255, blue: 15 / 255)
  static let text = Color(red: 238 / 255, green: 241 / 255, blue: 251 / 255)
  static let text2 = Color(red: 167 / 255, green: 176 / 255, blue: 204 / 255)
  static let aurora = Color(red: 79 / 255, green: 227 / 255, blue: 176 / 255)
  static let warn = Color(red: 242 / 255, green: 192 / 255, blue: 107 / 255)
}

extension SkyEntry {
  fileprivate var clouds: String? {
    // An unreachable hub's last value is no longer "now".
    guard status == .current, let cover = state?.cloud_cover else { return nil }
    let percent = Int((cover * 100).rounded())
    return tr("\(percent) % Wolken", "\(percent)% clouds")
  }

  fileprivate var taken: String? {
    guard let at = state?.imageDate else { return nil }
    let format = DateFormatter()
    format.locale = Locale(identifier: widgetEnglish ? "en_GB" : "de_DE")
    format.setLocalizedDateFormatFromTemplate(
      date.timeIntervalSince(at) < 86_400 ? "HHmm" : "dMMMHHmm")
    return tr("Bild \(format.string(from: at))", "Picture \(format.string(from: at))")
  }

  fileprivate var problem: String? {
    switch status {
    case .chooseCamera:
      return tr(
        "In der App bei einer Kamera „Als Widget“ wählen.",
        "In the app, choose “As widget” on a camera.")
    case .noAccess:
      return tr("Kein Zugriff mehr. In der App neu wählen.", "No access. Choose again in the app.")
    case .unreachable: return tr("Hub nicht erreichbar", "Hub not reachable")
    case .current:
      return state?.online == false ? tr("Kamera offline", "Camera offline") : nil
    }
  }

  fileprivate var tonight: String? { status == .current ? state?.tonight : nil }

  /// Nothing to show but a hint what to do.
  fileprivate var hintOnly: Bool { status == .chooseCamera || status == .noAccess }
}

struct SkyView: View {
  @Environment(\.widgetFamily) private var family
  let entry: SkyEntry

  var body: some View {
    if #available(iOS 16.0, *), family == .accessoryCircular {
      CloudRing(entry: entry).onWidgetBackground(.clear)
    } else if #available(iOS 16.0, *), family == .accessoryRectangular {
      TonightLine(entry: entry).onWidgetBackground(.clear)
    } else {
      home.foregroundColor(Sky.text).onWidgetBackground(Sky.bg)
    }
  }

  @ViewBuilder private var home: some View {
    if entry.hintOnly {
      VStack(alignment: .leading, spacing: 6) {
        title
        Text(entry.problem ?? "").font(.footnote).foregroundColor(Sky.text2)
      }
      .padding()
      .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    } else if family == .systemMedium {
      GeometryReader { space in
        HStack(spacing: 0) {
          SkyPicture(image: entry.image).frame(width: space.size.height, height: space.size.height)
          VStack(alignment: .leading, spacing: 4) {
            title
            lead(lines: 3)
            Spacer(minLength: 0)
            if entry.problem == nil, let clouds = entry.clouds { small(clouds) }
            if let taken = entry.taken { small(taken) }
          }
          .padding(12)
          .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
      }
    } else {
      GeometryReader { space in
        SkyPicture(image: entry.image)
          .frame(width: space.size.width, height: space.size.height)
          .overlay(caption, alignment: .bottom)
      }
    }
  }

  private var title: some View { Text(entry.name).font(.subheadline.bold()).lineLimit(1) }

  private func small(_ text: String) -> some View {
    Text(text).font(.caption).foregroundColor(Sky.text2).lineLimit(1)
  }

  /// The one line that matters: a problem, else tonight.
  @ViewBuilder private func lead(lines: Int) -> some View {
    if let problem = entry.problem {
      Text(problem).font(.footnote).foregroundColor(Sky.warn).lineLimit(lines)
    } else if let tonight = entry.tonight {
      Text(tonight).font(.footnote).foregroundColor(Sky.aurora).lineLimit(lines)
        .minimumScaleFactor(0.85)
    }
  }

  private var caption: some View {
    VStack(alignment: .leading, spacing: 2) {
      title
      if family == .systemLarge {
        lead(lines: 2)
        small([entry.clouds, entry.taken].compactMap { $0 }.joined(separator: " · "))
      } else if entry.problem != nil {
        lead(lines: 2)
      } else if let text = entry.clouds ?? entry.taken {
        small(text)
      }
    }
    .padding(12)
    .padding(.top, 20)
    .frame(maxWidth: .infinity, alignment: .leading)
    .background(
      LinearGradient(
        colors: [Sky.bg.opacity(0), Sky.bg.opacity(0.88)], startPoint: .top, endPoint: .bottom))
  }
}

/// The picture, or a plain night sky while there is none.
private struct SkyPicture: View {
  let image: UIImage?

  var body: some View {
    Color.clear.overlay(content).clipped()
  }

  @ViewBuilder private var content: some View {
    if let image = image {
      if #available(iOS 18.0, *) {
        // On a tinted home screen iOS would turn the picture into one plain area.
        Image(uiImage: image).resizable().widgetAccentedRenderingMode(.fullColor).scaledToFill()
      } else {
        Image(uiImage: image).resizable().scaledToFill()
      }
    } else {
      Circle()
        .fill(
          RadialGradient(
            colors: [
              Color(red: 0.05, green: 0.08, blue: 0.2), Color(red: 0.16, green: 0.2, blue: 0.36),
            ], center: .center, startRadius: 0, endRadius: 160)
        )
        .padding(8)
    }
  }
}

@available(iOS 16.0, *)
private struct CloudRing: View {
  let entry: SkyEntry

  var body: some View {
    let cover = entry.status == .current ? entry.state?.cloud_cover : nil
    Gauge(value: min(max(cover ?? 0, 0), 1)) {
      Image(systemName: "cloud")
    } currentValueLabel: {
      if let cover = cover {
        Text("\(Int((cover * 100).rounded()))%")
      } else {
        Image(systemName: "cloud")
      }
    }
    .gaugeStyle(.accessoryCircularCapacity)
    .accessibilityLabel(entry.clouds ?? tr("Wolken unbekannt", "Clouds unknown"))
  }
}

@available(iOS 16.0, *)
private struct TonightLine: View {
  let entry: SkyEntry

  var body: some View {
    VStack(alignment: .leading, spacing: 0) {
      Text(entry.name).font(.headline).lineLimit(1).widgetAccentable()
      Text(entry.problem ?? entry.tonight ?? entry.clouds ?? "–")
        .font(.caption).lineLimit(2).minimumScaleFactor(0.8)
    }
    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
  }
}

extension View {
  /// iOS 17 wants the background apart from the content; before, it is a plain one.
  @ViewBuilder fileprivate func onWidgetBackground(_ color: Color) -> some View {
    if #available(iOS 17.0, *) {
      containerBackground(color, for: .widget)
    } else {
      frame(maxWidth: .infinity, maxHeight: .infinity).background(color)
    }
  }
}
