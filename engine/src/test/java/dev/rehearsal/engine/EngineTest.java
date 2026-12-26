package dev.rehearsal.engine;

import static org.junit.jupiter.api.Assertions.*;

import java.io.BufferedWriter;
import java.io.StringWriter;
import java.util.List;
import org.junit.jupiter.api.Test;

class EngineTest {
  @Test
  void keepsSessionOrderForEqualTimestamps() {
    var w = Workload.of(List.of(new Event("a", 5, "BEGIN", 0), new Event("b", 1, "x", 1),
        new Event("a", 5, "COMMIT", 2)));
    assertEquals(List.of("BEGIN", "COMMIT"), w.sessions().get("a").stream().map(Event::sql).toList());
    assertEquals(15, w.spanMs());
  }

  @Test
  void rejectsEmptyWorkload() {
    assertThrows(IllegalArgumentException.class, () -> Workload.of(List.of()));
  }

  @Test
  void scheduleScalesWithSpeedAndLoops() {
    var s = new Schedule(1000, 100, 2);
    assertEquals(1000 + 25_000_000, s.dueNanos(50, 0));
    assertEquals(1000 + 75_000_000, s.dueNanos(50, 1));
    assertThrows(IllegalArgumentException.class, () -> new Schedule(0, 1, 0));
  }

  @Test
  void latencyCountsFromIntendedTimeNotActualStart() throws Exception {
    var text = new StringWriter();
    var recorder = new Recorder(new BufferedWriter(text));
    // Due at 0, held back until 900 ms, ran for 1 ms. The user waited 901 ms.
    recorder.add(new Recorder.Result(0, 900_000, 901_000, 1, ""));
    var w = recorder.drain();
    assertEquals(901, w.maxMs());
    assertEquals(0, recorder.drain().count());
  }

  @Test
  void quantileUsesNearestRank() {
    double[] v = {1, 2, 3, 4};
    assertEquals(2, Recorder.quantile(v, .5));
    assertEquals(4, Recorder.quantile(v, .99));
    assertEquals(0, Recorder.quantile(new double[0], .5));
  }

  @Test
  void argumentsAreValidated() {
    assertThrows(IllegalArgumentException.class, () -> Main.parse(new String[] {"--url", "x"}));
  }
}
