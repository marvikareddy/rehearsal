package dev.rehearsal.engine;

import com.fasterxml.jackson.annotation.JsonIgnoreProperties;
import com.fasterxml.jackson.annotation.JsonProperty;

/** One captured statement. {@code offsetMs} is relative to the start of the capture. */
@JsonIgnoreProperties(ignoreUnknown = true)
public record Event(
    @JsonProperty("s") String session,
    @JsonProperty("t") double offsetMs,
    @JsonProperty("q") String sql,
    @JsonProperty("f") int fingerprint) {}
