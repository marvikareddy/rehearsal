package dev.rehearsal.engine;

import java.io.BufferedWriter;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ConcurrentLinkedQueue;

/**
 * Collects results without making query threads do I/O or wait for each other.
 * A single thread drains the queue, writes every event and returns one live summary.
 */
public final class Recorder {
  public record Result(long dueUs, long startUs, long endUs, int fingerprint, String sqlState) {}

  public record Window(int count, int errors, double p50Ms, double p99Ms, double maxMs) {}

  private final ConcurrentLinkedQueue<Result> queue = new ConcurrentLinkedQueue<>();
  private final BufferedWriter out;

  public Recorder(BufferedWriter out) throws IOException {
    this.out = out;
    out.write("due_us,start_us,end_us,fingerprint,sqlstate\n");
  }

  public void add(Result r) {
    queue.add(r);
  }

  public Window drain() {
    List<Result> batch = new ArrayList<>();
    for (Result r; (r = queue.poll()) != null; ) batch.add(r);
    int errors = 0;
    double[] latency = new double[batch.size()];
    try {
      for (int i = 0; i < latency.length; i++) {
        Result r = batch.get(i);
        latency[i] = (r.endUs - r.dueUs) / 1000.0;
        if (!r.sqlState.isEmpty()) errors++;
        out.write(r.dueUs + "," + r.startUs + "," + r.endUs + "," + r.fingerprint + "," + r.sqlState + "\n");
      }
    } catch (IOException e) {
      throw new UncheckedIOException(e);
    }
    java.util.Arrays.sort(latency);
    return new Window(latency.length, errors, quantile(latency, .5), quantile(latency, .99), quantile(latency, 1));
  }

  /** Nearest-rank quantile of an already sorted array. */
  static double quantile(double[] sorted, double q) {
    if (sorted.length == 0) return 0;
    return sorted[Math.max(0, (int) Math.ceil(q * sorted.length) - 1)];
  }
}
