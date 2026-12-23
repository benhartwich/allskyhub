// Roadmap N12: notification rules of one's own (hub: api/app_rules.py).

/// The conditions of a rule. A change makes a new one.
class RuleSpec {
  const RuleSpec({
    this.evening = true,
    this.clear = true,
    this.hours = 2,
    this.noMoon = false,
    this.object,
    this.altitude = 30,
    this.sqm,
  });

  RuleSpec.fromJson(Map<String, dynamic> json)
    : evening = json['when'] == 'evening',
      clear = json['clear'] as bool? ?? false,
      hours = json['hours'] as int? ?? 2,
      noMoon = json['no_moon'] as bool? ?? false,
      object = json['object'] as String?,
      altitude = json['altitude'] as int? ?? 30,
      sqm = (json['sqm'] as num?)?.toDouble();

  /// In the evening from the forecast; else at once from the measurements.
  final bool evening;
  final bool clear;
  final int hours;
  final bool noMoon;
  final String? object;
  final int altitude;

  /// Measured darkness, mag/arcsec²; only for rules that speak at once.
  final double? sqm;

  bool get isEmpty =>
      !clear && !noMoon && object == null && (evening || sqm == null);

  Map<String, Object?> toJson() => {
    'when': evening ? 'evening' : 'now',
    'clear': clear,
    'hours': hours,
    'no_moon': noMoon,
    'object': object,
    'altitude': altitude,
    'sqm': evening ? null : sqm,
  };

  RuleSpec copyWith({
    bool? evening,
    bool? clear,
    int? hours,
    bool? noMoon,
    String? Function()? object,
    int? altitude,
    double? Function()? sqm,
  }) => RuleSpec(
    evening: evening ?? this.evening,
    clear: clear ?? this.clear,
    hours: hours ?? this.hours,
    noMoon: noMoon ?? this.noMoon,
    object: object == null ? this.object : object(),
    altitude: altitude ?? this.altitude,
    sqm: sqm == null ? this.sqm : sqm(),
  );
}

class NotifyRule {
  NotifyRule.fromJson(Map<String, dynamic> json)
    : id = json['id'] as String,
      name = json['name'] as String,
      camera = json['camera'] as String,
      enabled = json['enabled'] as bool,
      spec = RuleSpec.fromJson(json['spec'] as Map<String, dynamic>),
      sentence = json['sentence'] as String,
      byPush = json['by_push'] as bool,
      byMail = json['by_mail'] as bool,
      webhook = json['webhook'] as String? ?? '',
      webhookFormat = json['webhook_format'] as String? ?? 'text',
      problem = json['problem'] as String?;

  final String id;
  final String name;
  final String camera;
  final bool enabled;
  final RuleSpec spec;

  /// The rule in words, from the hub.
  final String sentence;
  final bool byPush;
  final bool byMail;
  final String webhook;
  final String webhookFormat;

  /// Why the last message did not reach the own address.
  final String? problem;
}

/// The rules and what a form for them needs.
class NotifyRules {
  NotifyRules.fromJson(Map<String, dynamic> json)
    : rules = [
        for (final r in json['rules'] as List<dynamic>)
          NotifyRule.fromJson(r as Map<String, dynamic>),
      ],
      cameras = _pairs(json['cameras'], 'id', 'name'),
      objects = _pairs(json['objects'], 'key', 'label'),
      presets = [
        for (final p in json['presets'] as List<dynamic>)
          (
            (p as Map<String, dynamic>)['name'] as String,
            RuleSpec.fromJson(p['spec'] as Map<String, dynamic>),
          ),
      ],
      maxRules = json['max_rules'] as int,
      pushAvailable = json['push_available'] as bool,
      mailAvailable = json['mail_available'] as bool;

  static List<(String, String)> _pairs(Object? list, String a, String b) => [
    for (final e in list! as List<dynamic>)
      ((e as Map<String, dynamic>)[a] as String, e[b] as String),
  ];

  final List<NotifyRule> rules;
  final List<(String, String)> cameras;
  final List<(String, String)> objects;
  final List<(String, RuleSpec)> presets;
  final int maxRules;
  final bool pushAvailable;
  final bool mailAvailable;
}

/// A rule in words and the past nights it would have fitted: (day, state), the state
/// `fits`, `clear`, `cloudy` or `unknown`; empty without measurements.
class RulePreview {
  RulePreview.fromJson(Map<String, dynamic> json)
    : sentence = json['sentence'] as String,
      nights = NotifyRules._pairs(json['nights'], 'day', 'state');

  final String sentence;
  final List<(String, String)> nights;

  int get fitted => nights.where((n) => n.$2 == 'fits').length;
}

/// The camera of a message sent by one of the user's own rules (the hub's
/// push/notify.py: kind `rule`); null for any other message.
String? cameraOfRule(Map<String, dynamic> data) {
  final camera = data['camera'];
  if (data['kind'] != 'rule' || camera is! String) return null;
  return RegExp(r'^[A-Za-z0-9]+$').hasMatch(camera) ? camera : null;
}
