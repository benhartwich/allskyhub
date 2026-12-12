// Timelapse player with a magnifier, like the hub's video_player.js (Benjamin, 2026-12-12):
// seek bar with milliseconds, ±1 s / ±10 s, single frames, loop, speeds 0.1× to 2× and a
// round magnifier ("Lupe") that follows the finger.

import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:video_player/video_player.dart';

import '../l10n.dart';

/// The agent's timelapse frame rate (products/build.py `timelapse_fps`).
const defaultTimelapseFps = 25.0;

const timelapseSpeeds = [0.1, 0.25, 0.5, 1.0, 2.0];

/// Frame k covers [k/fps, (k+1)/fps).
int frameAt(Duration position, double fps) =>
    (position.inMicroseconds * fps / 1e6 + 1e-6).floor();

/// The middle of frame [k], so rounding never lands on its neighbour.
Duration frameTime(int k, double fps) =>
    Duration(microseconds: ((k < 0 ? 0 : k) + 0.5) * 1e6 ~/ fps);

/// "01:05.250".
String clockMs(Duration d) {
  final ms = d.inMilliseconds < 0 ? 0 : d.inMilliseconds;
  final minutes = ms ~/ 60000;
  final seconds = (ms % 60000) / 1000;
  return '${minutes.toString().padLeft(2, '0')}:'
      '${seconds.toStringAsFixed(3).padLeft(6, '0')}';
}

/// "0,1×", "0,25×", "1×".
String speedLabel(double s) {
  var text = decimal(s, 2);
  text = text.replaceFirst(RegExp(r'[,.]?0+$'), '');
  return '$text×';
}

class TimelapsePlayer extends StatefulWidget {
  const TimelapsePlayer({
    super.key,
    required this.video,
    this.fps = defaultTimelapseFps,
  });

  final VideoPlayerController video;
  final double fps;

  @override
  State<TimelapsePlayer> createState() => _TimelapsePlayerState();
}

class _TimelapsePlayerState extends State<TimelapsePlayer> {
  bool _lens = false;
  double _zoom = 2.5;
  double _size = 180;
  Offset? _point; // finger position in the picture, in logical pixels
  double? _scrub; // seek bar value while dragging, in milliseconds

  VideoPlayerController get _video => widget.video;

  Future<void> _seek(Duration to) async {
    final end = _video.value.duration;
    final clamped = to < Duration.zero ? Duration.zero : (to > end ? end : to);
    await _video.seekTo(clamped);
  }

  Future<void> _jump(int seconds) =>
      _seek(_video.value.position + Duration(seconds: seconds));

  Future<void> _frame(int step) async {
    await _video.pause();
    // While playing, value.position is polled every 100 ms; ask for the current one.
    final position = await _video.position ?? _video.value.position;
    final k = frameAt(position, widget.fps);
    await _seek(frameTime(k + step, widget.fps));
  }

  Future<void> _toggle() =>
      _video.value.isPlaying ? _video.pause() : _video.play();

  Future<void> _speed(double s) async {
    try {
      await _video.setPlaybackSpeed(s);
    } on Object {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(
              tr(
                'Diese Geschwindigkeit kann das Gerät nicht abspielen.',
                'This device cannot play at that speed.',
              ),
            ),
          ),
        );
      }
    }
  }

  Widget _stage(VideoPlayerValue value) => Center(
    child: AspectRatio(
      aspectRatio: value.aspectRatio,
      child: LayoutBuilder(
        builder: (context, box) {
          final size = math.min(
            _size,
            math.max(80.0, box.biggest.shortestSide * 0.8),
          );
          final point = _point;
          void place(Offset p) => setState(
            () => _point = Offset(
              p.dx.clamp(0, box.maxWidth),
              p.dy.clamp(0, box.maxHeight),
            ),
          );
          return GestureDetector(
            key: const ValueKey('timelapse-stage'),
            behavior: HitTestBehavior.opaque,
            onTap: _lens ? null : _toggle,
            onTapDown: _lens ? (d) => place(d.localPosition) : null,
            onPanStart: _lens ? (d) => place(d.localPosition) : null,
            onPanUpdate: _lens ? (d) => place(d.localPosition) : null,
            child: Stack(
              clipBehavior: Clip.hardEdge,
              children: [
                Positioned.fill(child: VideoPlayer(_video)),
                if (_lens && point != null)
                  Positioned(
                    left: point.dx - size / 2,
                    top: point.dy - size / 2,
                    child: RawMagnifier(
                      key: const ValueKey('timelapse-lens'),
                      size: Size.square(size),
                      magnificationScale: _zoom,
                      decoration: const MagnifierDecoration(
                        shape: CircleBorder(
                          side: BorderSide(color: Colors.white, width: 2),
                        ),
                        shadows: [
                          BoxShadow(color: Colors.black54, blurRadius: 16),
                        ],
                      ),
                    ),
                  ),
              ],
            ),
          );
        },
      ),
    ),
  );

  Widget _button(
    String label,
    VoidCallback onPressed, {
    bool selected = false,
    Key? key,
  }) => selected
      ? FilledButton(
          key: key,
          style: _compact,
          onPressed: onPressed,
          child: Text(label),
        )
      : OutlinedButton(
          key: key,
          style: _compact,
          onPressed: onPressed,
          child: Text(label),
        );

  static final _compact = ButtonStyle(
    visualDensity: VisualDensity.compact,
    padding: WidgetStateProperty.all(
      const EdgeInsets.symmetric(horizontal: 10),
    ),
    minimumSize: WidgetStateProperty.all(const Size(44, 40)),
  );

  Widget _controls(VideoPlayerValue value) {
    final total = value.duration.inMilliseconds.toDouble();
    final position = value.position.inMilliseconds.toDouble().clamp(
      0.0,
      total > 0 ? total : 0.0,
    );
    final frame = tr('Bild', 'Frame');
    return Padding(
      padding: const EdgeInsets.fromLTRB(12, 4, 12, 12),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          Row(
            children: [
              Expanded(
                child: Slider(
                  key: const ValueKey('timelapse-seek'),
                  value: _scrub ?? position,
                  max: total > 0 ? total : 1,
                  onChanged: total > 0
                      ? (v) {
                          setState(() => _scrub = v);
                          _seek(Duration(milliseconds: v.round()));
                        }
                      : null,
                  onChangeEnd: (_) => setState(() => _scrub = null),
                ),
              ),
              Text(
                '${clockMs(value.position)} / ${clockMs(value.duration)}',
                style: const TextStyle(
                  fontFeatures: [FontFeature.tabularFigures()],
                  fontSize: 12,
                ),
              ),
            ],
          ),
          Wrap(
            alignment: WrapAlignment.center,
            spacing: 6,
            runSpacing: 6,
            children: [
              _button('−10 s', () => _jump(-10)),
              _button('−1 s', () => _jump(-1)),
              _button(
                '◀ $frame',
                () => _frame(-1),
                key: const ValueKey('frame-back'),
              ),
              _button(
                value.isPlaying
                    ? '❚❚ ${tr('Pause', 'Pause')}'
                    : '▶ ${tr('Abspielen', 'Play')}',
                _toggle,
                selected: true,
              ),
              _button(
                '$frame ▶',
                () => _frame(1),
                key: const ValueKey('frame-next'),
              ),
              _button('+1 s', () => _jump(1)),
              _button('+10 s', () => _jump(10)),
              _button(
                '↻ ${tr('Schleife', 'Loop')}',
                () => _video.setLooping(!value.isLooping),
                selected: value.isLooping,
              ),
              _button(
                '🔍 ${tr('Lupe', 'Magnifier')}',
                () => setState(() => _lens = !_lens),
                selected: _lens,
                key: const ValueKey('lens-toggle'),
              ),
            ],
          ),
          if (_lens)
            Row(
              children: [
                Text(
                  '${tr('Vergrößerung', 'Magnification')} ${decimal(_zoom, 1)}×',
                  style: const TextStyle(fontSize: 12),
                ),
                Expanded(
                  child: Slider(
                    value: _zoom,
                    min: 1.5,
                    max: 8,
                    divisions: 13,
                    onChanged: (v) => setState(() => _zoom = v),
                  ),
                ),
                Text(tr('Größe', 'Size'), style: const TextStyle(fontSize: 12)),
                Expanded(
                  child: Slider(
                    value: _size,
                    min: 100,
                    max: 360,
                    onChanged: (v) => setState(() => _size = v),
                  ),
                ),
              ],
            ),
          const SizedBox(height: 4),
          Wrap(
            alignment: WrapAlignment.center,
            crossAxisAlignment: WrapCrossAlignment.center,
            spacing: 6,
            runSpacing: 6,
            children: [
              Text(
                tr('Geschwindigkeit', 'Speed'),
                style: const TextStyle(fontSize: 12),
              ),
              for (final s in timelapseSpeeds)
                _button(
                  speedLabel(s),
                  () => _speed(s),
                  selected: value.playbackSpeed == s,
                ),
            ],
          ),
          const SizedBox(height: 6),
          Text(
            '$frame ${frameAt(value.position, widget.fps)}'
            ' · ${widget.fps.round()} fps',
            style: const TextStyle(fontSize: 12, color: Colors.white70),
          ),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) =>
      ValueListenableBuilder<VideoPlayerValue>(
        valueListenable: _video,
        builder: (context, value, _) => Column(
          children: [
            Expanded(child: _stage(value)),
            SafeArea(
              top: false,
              child: ConstrainedBox(
                constraints: BoxConstraints(
                  maxHeight: MediaQuery.sizeOf(context).height * 0.5,
                ),
                child: SingleChildScrollView(child: _controls(value)),
              ),
            ),
          ],
        ),
      );
}
