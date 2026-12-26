package dev.rehearsal.engine;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.DriverManager;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Map;
import java.util.Properties;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Process protocol: one JSON object per line on stdout (ready, started, window, done).
 * The parent writes GO to begin and STOP to finish. End of input also stops the engine, so a
 * crashed worker never leaves traffic running.
 */
public final class Main {
  private static final ObjectMapper JSON = new ObjectMapper();

  public static void main(String[] argv) throws Exception {
    Map<String, String> args = parse(argv);
    Workload workload = Workload.load(Path.of(args.get("workload")));
    double speed = Double.parseDouble(args.getOrDefault("speed", "1"));
    long maxSeconds = Long.parseLong(args.getOrDefault("max-seconds", "300"));

    Properties props = new Properties();
    props.setProperty("user", args.get("user"));
    // Read from the environment so the password is not visible in the process list.
    props.setProperty("password", System.getenv().getOrDefault("REPLAY_PASSWORD", ""));
    props.setProperty("preferQueryMode", "simple");
    props.setProperty("ApplicationName", "rehearsal-replay");
    props.setProperty("connectTimeout", "10");
    SessionRunner.Connector connector = () -> DriverManager.getConnection(args.get("url"), props);

    int n = workload.sessions().size();
    var ready = new CountDownLatch(n);
    var go = new CountDownLatch(1);
    var stop = new AtomicBoolean();
    var schedule = new AtomicReference<Schedule>();
    var stdin = new BufferedReader(new InputStreamReader(System.in));

    try (var writer = Files.newBufferedWriter(Path.of(args.get("out")))) {
      var recorder = new Recorder(writer);
      var threads = new ArrayList<Thread>();
      for (var events : workload.sessions().values()) {
        threads.add(Thread.ofVirtual().start(
            new SessionRunner(events, connector, ready, go, schedule::get, stop, recorder)));
      }
      if (!ready.await(30, TimeUnit.SECONDS)) throw new IllegalStateException("sessions did not connect in time");
      emit(Map.of("type", "ready", "sessions", n, "events", workload.size(), "span_ms", workload.spanMs()));

      if (!"GO".equals(stdin.readLine())) return;
      long epochMs = System.currentTimeMillis();
      schedule.set(new Schedule(System.nanoTime(), workload.spanMs(), speed));
      go.countDown();
      emit(Map.of("type", "started", "epoch_ms", epochMs));

      Thread.ofPlatform().daemon().start(() -> {
        try {
          for (String line; (line = stdin.readLine()) != null && !line.equals("STOP"); ) { }
        } catch (java.io.IOException ignored) {
          // Treated the same as end of input.
        }
        stop.set(true);
      });

      long start = System.nanoTime();
      while (!stop.get() && System.nanoTime() - start < maxSeconds * 1_000_000_000L) {
        Thread.sleep(200);
        report(recorder, start);
      }
      stop.set(true);
      long deadline = System.nanoTime() + 5_000_000_000L;
      for (Thread t : threads) {
        t.join(java.time.Duration.ofNanos(Math.max(1, deadline - System.nanoTime())));
      }
      report(recorder, start);
      writer.flush();
      emit(Map.of("type", "done"));
    }
    System.exit(0);
  }

  private static void report(Recorder recorder, long start) throws Exception {
    var w = recorder.drain();
    emit(Map.of("type", "window", "t_ms", (System.nanoTime() - start) / 1_000_000, "count", w.count(),
        "errors", w.errors(), "p50_ms", w.p50Ms(), "p99_ms", w.p99Ms(), "max_ms", w.maxMs()));
  }

  private static synchronized void emit(Map<String, ?> message) throws Exception {
    System.out.println(JSON.writeValueAsString(message));
    System.out.flush();
  }

  static Map<String, String> parse(String[] argv) {
    var out = new HashMap<String, String>();
    for (int i = 0; i + 1 < argv.length; i += 2) {
      if (!argv[i].startsWith("--")) throw new IllegalArgumentException("unexpected argument " + argv[i]);
      out.put(argv[i].substring(2), argv[i + 1]);
    }
    for (String key : new String[] {"url", "user", "workload", "out"}) {
      if (!out.containsKey(key)) throw new IllegalArgumentException("missing --" + key);
    }
    return out;
  }
}
