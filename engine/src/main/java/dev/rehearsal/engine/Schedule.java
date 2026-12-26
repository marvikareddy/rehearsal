package dev.rehearsal.engine;

/** Maps captured offsets to intended execution times. The schedule never adapts to a slow server. */
public record Schedule(long startNanos, double spanMs, double speed) {
  public Schedule {
    if (!(speed > 0)) throw new IllegalArgumentException("speed must be positive");
  }

  public long dueNanos(double offsetMs, long loop) {
    return startNanos + (long) ((loop * spanMs + offsetMs) / speed * 1_000_000);
  }
}
