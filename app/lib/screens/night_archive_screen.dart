// Roadmap N13: the night archive: a year's calendar, filters, stars and notes.

import 'package:flutter/material.dart';

import '../api/hub_client.dart';
import '../api/night_archive.dart';
import '../design.dart';
import '../l10n.dart';
import 'gallery_screens.dart';

/// "5,5 Std. klar · 12 Meteore (Leoniden) · 21,2 mag · Mond 3 %"
String nightFacts(ArchiveNight n) => [
  if (n.clearHours case final hours?)
    '${n.estimated ? '~' : ''}${decimal(hours, 1)} ${tr('Std. klar', 'h clear')}'
  else
    tr('keine Messwerte', 'no measurements'),
  if (n.meteors > 0)
    tr(
      '${n.meteors} Meteor${n.meteors == 1 ? '' : 'e'}',
      '${n.meteors} meteor${n.meteors == 1 ? '' : 's'}',
    ),
  ?n.shower,
  if (n.aurora > 0) tr('Polarlicht', 'aurora'),
  if (n.storms > 0) tr('Gewitter', 'thunderstorm'),
  if (n.bestSqm case final sqm?) '${decimal(sqm, 1)} mag',
  '${tr('Mond', 'moon')} ${(n.moon * 100).round()} %',
].join(' · ');

String _filterName(NightFilter f) => switch (f) {
  NightFilter.clear => tr('Klar', 'Clear'),
  NightFilter.noMoon => tr('Ohne hellen Mond', 'No bright moon'),
  NightFilter.meteors => tr('Viele Meteore', 'Many meteors'),
  NightFilter.aurora => tr('Polarlicht', 'Aurora'),
  NightFilter.dark => tr('Besonders dunkel', 'Especially dark'),
  NightFilter.favorite => tr('Favoriten', 'Favourites'),
  NightFilter.note => tr('Mit Notiz', 'With a note'),
};

String _sortName(NightSort s) => switch (s) {
  NightSort.newest => tr('Neueste zuerst', 'Newest first'),
  NightSort.clearest => tr('Klarste zuerst', 'Clearest first'),
  NightSort.meteors => tr('Meiste Meteore', 'Most meteors'),
  NightSort.darkest => tr('Dunkelste zuerst', 'Darkest first'),
};

class NightArchiveScreen extends StatefulWidget {
  const NightArchiveScreen({
    super.key,
    required this.client,
    required this.camera,
  });

  final HubClient client;
  final Camera camera;

  @override
  State<NightArchiveScreen> createState() => _NightArchiveScreenState();
}

class _NightArchiveScreenState extends State<NightArchiveScreen> {
  NightArchive? _archive;
  bool _failed = false;
  bool _oldHub = false;
  int? _year;
  final _filters = <NightFilter>{};
  NightSort _sort = NightSort.newest;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    try {
      final archive = await widget.client.nightArchive(widget.camera.id);
      if (!mounted) return;
      setState(() {
        _archive = archive;
        _failed = false;
        final years = archive.nights.map((n) => n.year).toSet();
        if (!years.contains(_year)) {
          _year = archive.nights.isEmpty ? null : archive.nights.first.year;
        }
      });
    } on HubException catch (e) {
      if (!mounted) return;
      setState(() => e.statusCode == 404 ? _oldHub = true : _failed = true);
    } on Exception {
      if (mounted) setState(() => _failed = true);
    }
  }

  Future<void> _star(ArchiveNight n) async {
    final on = !n.favorite;
    setState(() => n.favorite = on);
    try {
      await widget.client.setFavorite(widget.camera.id, n.id, on);
    } on Exception catch (e) {
      if (!mounted) return;
      setState(() => n.favorite = !on);
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(
            e is HubException
                ? e.message
                : tr(
                    'Der Hub ist nicht erreichbar.',
                    'The hub cannot be reached.',
                  ),
          ),
        ),
      );
    }
  }

  Future<void> _open(ArchiveNight n) async {
    await Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (_) => _ArchivedNight(
          client: widget.client,
          camera: widget.camera,
          night: n,
          star: _archive!.mayStar ? () => _star(n) : null,
        ),
      ),
    );
    if (mounted) setState(() {}); // its star or note may have changed
  }

  @override
  Widget build(BuildContext context) {
    // A self-hosted hub may be older than the app: the list as it was.
    if (_oldHub) {
      return NightsScreen(client: widget.client, camera: widget.camera);
    }
    final archive = _archive;
    return Scaffold(
      appBar: AppBar(
        title: Text(
          '${tr('Nachtarchiv', 'Night archive')} · ${widget.camera.name}',
        ),
      ),
      body: RefreshIndicator(
        onRefresh: _load,
        child: archive == null
            ? _failed
                  ? _message(
                      tr(
                        'Das Archiv konnte nicht geladen werden.',
                        'The archive could not be loaded.',
                      ),
                      retry: true,
                    )
                  : const Center(child: CircularProgressIndicator())
            : archive.nights.isEmpty
            ? _message(
                tr(
                  'Noch keine Nächte im Archiv. Die erste erscheint, sobald die Kamera '
                      'eine Nacht aufgenommen hat.',
                  'No nights in the archive yet. The first appears once the camera has '
                      'recorded a night.',
                ),
              )
            : _nights(archive),
      ),
    );
  }

  Widget _message(String text, {bool retry = false}) => ListView(
    padding: const EdgeInsets.all(32),
    children: [
      Text(text, textAlign: TextAlign.center),
      if (retry)
        Center(
          child: TextButton(
            onPressed: _load,
            child: Text(tr('Erneut versuchen', 'Try again')),
          ),
        ),
    ],
  );

  Widget _nights(NightArchive archive) {
    final years = {for (final n in archive.nights) n.year}.toList();
    final ofYear = [
      for (final n in archive.nights)
        if (n.year == _year) n,
    ];
    final found = searchNights(ofYear, _filters, _sort);
    return ListView.builder(
      padding: const EdgeInsets.only(bottom: 24),
      itemCount: found.isEmpty ? 2 : found.length + 1,
      itemBuilder: (context, i) {
        if (i == 0) return _head(years, ofYear, found);
        if (found.isEmpty) {
          return Padding(
            padding: const EdgeInsets.all(16),
            child: Text(
              tr(
                'Keine Nacht passt zu allen Filtern. Nimm einen weg.',
                'No night passes all filters. Take one away.',
              ),
            ),
          );
        }
        return _row(found[i - 1], archive.mayStar);
      },
    );
  }

  Widget _head(
    List<int> years,
    List<ArchiveNight> ofYear,
    List<ArchiveNight> found,
  ) => Padding(
    padding: const EdgeInsets.fromLTRB(16, 12, 16, 8),
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Wrap(
          spacing: 8,
          children: [
            for (final f in NightFilter.values)
              FilterChip(
                key: ValueKey('filter-${f.name}'),
                label: Text(_filterName(f)),
                selected: _filters.contains(f),
                onSelected: (on) =>
                    setState(() => on ? _filters.add(f) : _filters.remove(f)),
              ),
          ],
        ),
        Row(
          children: [
            if (years.length > 1)
              DropdownButton<int>(
                key: const Key('archive-year'),
                value: _year,
                items: [
                  for (final y in years)
                    DropdownMenuItem(value: y, child: Text('$y')),
                ],
                onChanged: (y) => setState(() => _year = y),
              )
            else
              Text('$_year', style: Theme.of(context).textTheme.titleMedium),
            const Spacer(),
            DropdownButton<NightSort>(
              key: const Key('archive-sort'),
              value: _sort,
              items: [
                for (final s in NightSort.values)
                  DropdownMenuItem(value: s, child: Text(_sortName(s))),
              ],
              onChanged: (s) => setState(() => _sort = s ?? _sort),
            ),
          ],
        ),
        const SizedBox(height: 8),
        YearCalendar(
          year: _year!,
          nights: ofYear,
          marked: _filters.isEmpty ? null : {for (final n in found) n.id},
          onTap: _open,
        ),
        const SizedBox(height: 12),
        Text(
          tr(
            '${found.length} von ${ofYear.length} Nächten',
            '${found.length} of ${ofYear.length} nights',
          ),
          key: const Key('archive-count'),
          style: Theme.of(context).textTheme.titleMedium,
        ),
      ],
    ),
  );

  Widget _row(ArchiveNight n, bool mayStar) => InkWell(
    key: ValueKey('night-${n.id}'),
    onTap: () => _open(n),
    child: Padding(
      padding: const EdgeInsets.fromLTRB(16, 10, 4, 10),
      child: Row(
        children: [
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              spacing: 4,
              children: [
                Text(
                  nightTitle(n.night),
                  style: Theme.of(context).textTheme.titleSmall,
                ),
                if (n.keogram)
                  ClipRRect(
                    borderRadius: BorderRadius.circular(6),
                    child: Image.network(
                      widget.client
                          .productUrl(
                            widget.camera.id,
                            n.id,
                            'keogram.jpg',
                            thumb: true,
                          )
                          .toString(),
                      headers: widget.client.authHeaders,
                      height: 36,
                      width: double.infinity,
                      fit: BoxFit.fill,
                      excludeFromSemantics: true,
                      errorBuilder: (_, _, _) => const SizedBox(height: 36),
                    ),
                  )
                else if (!n.pictures)
                  Text(
                    tr(
                      'Bilder abgelaufen, die Messwerte bleiben',
                      'Pictures expired, the numbers stay',
                    ),
                    style: Theme.of(context).textTheme.bodySmall,
                  ),
                Text(
                  nightFacts(n),
                  style: Theme.of(context).textTheme.bodySmall,
                ),
                if (n.note.isNotEmpty) Text(n.note),
              ],
            ),
          ),
          _Star(n: n, onPressed: mayStar ? () => _star(n) : null),
        ],
      ),
    ),
  );
}

class _Star extends StatelessWidget {
  const _Star({required this.n, required this.onPressed});

  final ArchiveNight n;

  /// Null for someone who only looks: the star shows, but cannot be changed.
  final VoidCallback? onPressed;

  @override
  Widget build(BuildContext context) {
    if (onPressed == null && !n.favorite) return const SizedBox(width: 48);
    return IconButton(
      key: ValueKey('star-${n.id}'),
      isSelected: n.favorite,
      tooltip: n.favorite
          ? tr('Favorit entfernen', 'Remove from favourites')
          : tr('Als Favorit behalten', 'Keep as a favourite'),
      icon: const Icon(Icons.star_border),
      selectedIcon: const Icon(Icons.star, color: Sky.warn),
      onPressed: onPressed,
    );
  }
}

/// A year at a glance: a row for each month, a cell for each day, the lighter the longer
/// it was clear. Nights that miss the filters are dimmed; a tap opens the night. The list
/// below has the same nights for screen readers.
class YearCalendar extends StatelessWidget {
  const YearCalendar({
    super.key,
    required this.year,
    required this.nights,
    required this.onTap,
    this.marked,
  });

  final int year;
  final List<ArchiveNight> nights;
  final Set<String>? marked;
  final ValueChanged<ArchiveNight> onTap;

  static const _left = 30.0;
  static const _row = 16.0;

  @override
  Widget build(BuildContext context) => ExcludeSemantics(
    child: LayoutBuilder(
      builder: (context, box) {
        final cell = (box.maxWidth - _left) / 31;
        return GestureDetector(
          key: const Key('archive-calendar'),
          onTapUp: (tap) {
            final day = ((tap.localPosition.dx - _left) / cell).floor() + 1;
            final month = (tap.localPosition.dy / _row).floor() + 1;
            for (final n in nights) {
              final d = n.night.evening;
              if (d.month == month && d.day == day) return onTap(n);
            }
          },
          child: CustomPaint(
            size: Size(box.maxWidth, _row * 12),
            painter: _YearPainter(
              nights: [...nights],
              stars: {
                for (final n in nights)
                  if (n.favorite) n.id,
              },
              marked: marked,
              year: year,
              text: Theme.of(context).textTheme.bodySmall!,
            ),
          ),
        );
      },
    ),
  );
}

class _YearPainter extends CustomPainter {
  _YearPainter({
    required this.nights,
    required this.stars,
    required this.marked,
    required this.year,
    required this.text,
  });

  final List<ArchiveNight> nights;
  final Set<String> stars;
  final Set<String>? marked;
  final int year;
  final TextStyle text;

  static const _shades = [
    Color(0x1A8FAAFF),
    Color(0xFF2C4478),
    Color(0xFF4C74C4),
    Color(0xFFA3C4FF),
  ];

  @override
  void paint(Canvas canvas, Size size) {
    const left = YearCalendar._left, row = YearCalendar._row;
    final cell = (size.width - left) / 31;
    for (var m = 0; m < 12; m++) {
      TextPainter(
          text: TextSpan(text: monthsShort[m], style: text),
          textDirection: TextDirection.ltr,
        )
        ..layout()
        ..paint(canvas, Offset(0, m * row));
    }
    for (final n in nights) {
      final d = n.night.evening;
      final rect = RRect.fromRectAndRadius(
        Rect.fromLTWH(
          left + (d.day - 1) * cell + .75,
          (d.month - 1) * row + 1.5,
          cell - 1.5,
          row - 3,
        ),
        const Radius.circular(2.5),
      );
      final dim = marked != null && !marked!.contains(n.id) ? .25 : 1.0;
      final level = n.level;
      final shade = level == null ? const Color(0x4D8FAAFF) : _shades[level];
      canvas.drawRRect(
        rect,
        Paint()
          ..color = shade.withValues(alpha: shade.a * dim)
          ..style = level == null ? PaintingStyle.stroke : PaintingStyle.fill,
      );
      if (stars.contains(n.id)) {
        canvas.drawRRect(
          rect,
          Paint()
            ..color = Sky.warn
            ..style = PaintingStyle.stroke
            ..strokeWidth = 1.5,
        );
      }
    }
  }

  @override
  bool shouldRepaint(_YearPainter old) => true;
}

/// A night from the archive with its star and note.
class _ArchivedNight extends StatefulWidget {
  const _ArchivedNight({
    required this.client,
    required this.camera,
    required this.night,
    required this.star,
  });

  final HubClient client;
  final Camera camera;
  final ArchiveNight night;
  final Future<void> Function()? star;

  @override
  State<_ArchivedNight> createState() => _ArchivedNightState();
}

class _ArchivedNightState extends State<_ArchivedNight> {
  Future<void> _write() async {
    final n = widget.night;
    final text = await showDialog<String>(
      context: context,
      builder: (_) => _NoteDialog(n.note),
    );
    if (text == null || text == n.note) return;
    try {
      await widget.client.setNote(widget.camera.id, n.id, text);
      if (mounted) setState(() => n.note = text);
    } on Exception {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(
            tr(
              'Die Notiz konnte nicht gespeichert werden.',
              'The note could not be saved.',
            ),
          ),
        ),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    final n = widget.night;
    return NightScreen(
      client: widget.client,
      camera: widget.camera,
      night: n.night,
      actions: [
        IconButton(
          key: const Key('night-note'),
          tooltip: tr('Notiz', 'Note'),
          icon: Icon(n.note.isEmpty ? Icons.edit_note : Icons.sticky_note_2),
          onPressed: _write,
        ),
        _Star(
          n: n,
          onPressed: widget.star == null
              ? null
              : () async {
                  final done = widget.star!();
                  setState(() {});
                  await done;
                  if (mounted) setState(() {});
                },
        ),
      ],
      header: Padding(
        padding: const EdgeInsets.fromLTRB(12, 12, 12, 4),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          spacing: 6,
          children: [
            Text(nightFacts(n)),
            if (n.note.isNotEmpty)
              Text(n.note, key: const Key('night-note-text')),
            if (!n.pictures)
              Text(
                tr(
                  'Die Bilder dieser Nacht sind abgelaufen, ihre Zahlen bleiben. Mit '
                      'einem Stern behält der Hub künftig Keogramm, Sternspuren, '
                      'Zeitraffer und das beste Bild einer Nacht.',
                  "This night's pictures have expired, its numbers stay. With a star "
                      "the hub keeps a night's keogram, star trails, timelapse and best "
                      'picture from now on.',
                ),
                style: Theme.of(context).textTheme.bodySmall,
              ),
          ],
        ),
      ),
    );
  }
}

class _NoteDialog extends StatefulWidget {
  const _NoteDialog(this.note);

  final String note;

  @override
  State<_NoteDialog> createState() => _NoteDialogState();
}

class _NoteDialogState extends State<_NoteDialog> {
  late final _text = TextEditingController(text: widget.note);

  @override
  void dispose() {
    _text.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => AlertDialog(
    title: Text(tr('Was war besonders?', 'What was special?')),
    content: TextField(
      key: const Key('note-field'),
      controller: _text,
      maxLength: 500,
      maxLines: 4,
      minLines: 2,
      autofocus: true,
      decoration: InputDecoration(
        helperText: tr('Nur du siehst das.', 'Only you see this.'),
      ),
    ),
    actions: [
      TextButton(
        onPressed: () => Navigator.pop(context),
        child: Text(tr('Abbrechen', 'Cancel')),
      ),
      FilledButton(
        onPressed: () => Navigator.pop(context, _text.text.trim()),
        child: Text(tr('Speichern', 'Save')),
      ),
    ],
  );
}
