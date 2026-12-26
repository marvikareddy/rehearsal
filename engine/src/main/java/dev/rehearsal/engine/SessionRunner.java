package dev.rehearsal.engine;

import java.sql.Connection;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.locks.LockSupport;
import java.util.function.Supplier;

/** Replays one captured session on one connection, in order. Runs on a virtual thread. */
final class SessionRunner implements Runnable {
  interface Connector {
    Connection open() throws SQLException;
  }

  private final List<Event> events;
  private final Connector connector;
  private final CountDownLatch ready;
  private final CountDownLatch go;
  private final Supplier<Schedule> schedule;
  private final AtomicBoolean stop;
  private final Recorder recorder;
  private Connection connection;

  SessionRunner(List<Event> events, Connector connector, CountDownLatch ready, CountDownLatch go,
      Supplier<Schedule> schedule, AtomicBoolean stop, Recorder recorder) {
    this.events = events;
    this.connector = connector;
    this.ready = ready;
    this.go = go;
    this.schedule = schedule;
    this.stop = stop;
    this.recorder = recorder;
  }

  @Override
  public void run() {
    try {
      try {
        connection = connector.open();
      } finally {
        ready.countDown();
      }
      go.await();
      Schedule plan = schedule.get();
      for (long loop = 0; !stop.get(); loop++) {
        for (Event event : events) {
          if (!waitUntil(plan.dueNanos(event.offsetMs(), loop))) return;
          execute(event, plan, loop);
        }
        rollbackLeftovers();
      }
    } catch (SQLException e) {
      System.err.println("session could not connect: " + e.getMessage());
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
    } finally {
      close();
    }
  }

  private void execute(Event event, Schedule plan, long loop) {
    long start = System.nanoTime();
    String state = "";
    try {
      if (connection == null) connection = connector.open();
      try (Statement statement = connection.createStatement()) {
        boolean rows = statement.execute(event.sql());
        // Read every row: a client that ignores results would understate latency.
        while (rows || statement.getUpdateCount() != -1) {
          if (rows) try (var rs = statement.getResultSet()) { while (rs.next()) { } }
          rows = statement.getMoreResults();
        }
      }
    } catch (SQLException e) {
      state = e.getSQLState() == null ? "XX000" : e.getSQLState();
      if (state.startsWith("08") || state.startsWith("57P")) close();
    }
    long origin = plan.startNanos();
    recorder.add(new Recorder.Result((plan.dueNanos(event.offsetMs(), loop) - origin) / 1000,
        (start - origin) / 1000, (System.nanoTime() - origin) / 1000, event.fingerprint(), state));
  }

  private boolean waitUntil(long due) {
    for (long left; (left = due - System.nanoTime()) > 0; ) {
      if (stop.get()) return false;
      LockSupport.parkNanos(Math.min(left, 100_000_000));
    }
    return !stop.get();
  }

  /** A capture can end mid-transaction; do not carry its locks into the next loop. */
  private void rollbackLeftovers() {
    if (connection == null) return;
    try (Statement s = connection.createStatement()) {
      s.execute("ROLLBACK");
    } catch (SQLException e) {
      close();
    }
  }

  private void close() {
    try {
      if (connection != null) connection.close();
    } catch (SQLException ignored) {
      // The connection is being discarded either way.
    }
    connection = null;
  }
}
