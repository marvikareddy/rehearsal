package dev.rehearsal.engine;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.BufferedReader;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** A capture grouped by session. Order inside a session is preserved so transactions replay correctly. */
public record Workload(Map<String, List<Event>> sessions, double spanMs, int size) {

  public static Workload load(Path file) throws IOException {
    var mapper = new ObjectMapper();
    var events = new ArrayList<Event>();
    try (BufferedReader reader = Files.newBufferedReader(file)) {
      for (String line; (line = reader.readLine()) != null; ) {
        if (!line.isBlank()) events.add(mapper.readValue(line, Event.class));
      }
    }
    return of(events);
  }

  public static Workload of(List<Event> events) {
    if (events.isEmpty()) throw new IllegalArgumentException("workload is empty");
    var sessions = new LinkedHashMap<String, List<Event>>();
    double span = 0;
    for (Event e : events) {
      if (e.offsetMs() < 0) throw new IllegalArgumentException("negative event offset");
      sessions.computeIfAbsent(e.session(), k -> new ArrayList<>()).add(e);
      span = Math.max(span, e.offsetMs());
    }
    // List.sort is stable: statements with equal offsets keep their captured order.
    sessions.values().forEach(l -> l.sort(Comparator.comparingDouble(Event::offsetMs)));
    // A small gap stops the last event of one loop colliding with the first of the next.
    return new Workload(sessions, span + 10, events.size());
  }
}
