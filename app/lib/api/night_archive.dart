// Roadmap N13: every night of a camera in numbers (hub: api/app_archive.py).

import 'hub_client.dart' show Night;

class ArchiveNight {
  ArchiveNight.fromJson(Map<String, dynamic> json)
    : night = Night.fromJson(json),
      clearHours = (json['clear_hours'] as num?)?.toDouble(),
      estimated = json['estimated'] as bool? ?? false,
      bestSqm = (json['best_sqm'] as num?)?.toDouble(),
      darkest = json['darkest'] as bool? ?? false,
      meteors = json['meteors'] as int? ?? 0,
      shower = json['shower'] as String?,
      aurora = json['aurora'] as int? ?? 0,
      storms = json['storms'] as int? ?? 0,
      moon = (json['moon'] as num? ?? 0).toDouble(),
      favorite = json['favorite'] as bool? ?? false,
      note = json['note'] as String? ?? '',
      keogram = json['keogram'] as bool? ?? false;

  final Night night;
  final double? clearHours;

  /// Judged from the timelapse, not measured.
  final bool estimated;
  final double? bestSqm;

  /// Among the darkest tenth of this camera's nights.
  final bool darkest;
  final int meteors;
  final String? shower;
  final int aurora;
  final int storms;

  /// The moon's lit share around midnight.
  final double moon;
  bool favorite;
  String note;
  final bool keogram;

  String get id => night.nightId;
  int get year => night.evening.year;

  /// Something to look at is still on the hub.
  bool get pictures => night.frames > 0 || night.products > 0;

  /// The calendar's shade: 0 cloudy, 1 clear for a while, 2 from 2 h, 3 from 6 h; null
  /// without measurements.
  int? get level => switch (clearHours) {
    null => null,
    >= 6 => 3,
    >= 2 => 2,
    >= 0.5 => 1,
    _ => 0,
  };
}

enum NightFilter {
  clear,
  noMoon,
  meteors,
  aurora,
  dark,
  favorite,
  note;

  /// The same limits as on the web (devices/night_archive.py).
  bool passes(ArchiveNight n) => switch (this) {
    clear => (n.clearHours ?? 0) >= 2,
    noMoon => n.moon < 0.3,
    meteors => n.meteors >= 10,
    aurora => n.aurora > 0,
    dark => n.darkest,
    favorite => n.favorite,
    note => n.note.isNotEmpty,
  };
}

enum NightSort {
  newest,
  clearest,
  meteors,
  darkest;

  double _key(ArchiveNight n) => switch (this) {
    newest => 0,
    clearest => n.clearHours ?? -1,
    meteors => n.meteors.toDouble(),
    darkest => n.bestSqm ?? -1,
  };
}

/// The nights that pass every filter; equal ones the newest first.
List<ArchiveNight> searchNights(
  Iterable<ArchiveNight> nights,
  Set<NightFilter> filters, [
  NightSort sort = NightSort.newest,
]) =>
    nights.where((n) => filters.every((f) => f.passes(n))).toList()
      ..sort((a, b) {
        final by = sort._key(b).compareTo(sort._key(a));
        return by != 0 ? by : b.id.compareTo(a.id);
      });

class NightArchive {
  NightArchive.fromJson(Map<String, dynamic> json)
    : nights = [
        for (final n in json['nights'] as List<dynamic>)
          ArchiveNight.fromJson(n as Map<String, dynamic>),
      ],
      mayStar = json['may_star'] as bool? ?? false;

  final List<ArchiveNight> nights;

  /// Whether this user may set stars (they keep pictures on the hub).
  final bool mayStar;
}
