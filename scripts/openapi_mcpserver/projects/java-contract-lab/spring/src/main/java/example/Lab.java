package example;

import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import com.fasterxml.jackson.databind.ObjectMapper;
import jakarta.validation.Valid;
import jakarta.validation.Validator;
import jakarta.validation.constraints.*;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;
import io.swagger.v3.oas.annotations.Operation;
import io.swagger.v3.oas.annotations.media.Content;
import io.swagger.v3.oas.annotations.media.Schema;

@SpringBootApplication
@RestController
public class Lab {
    private final ObjectMapper mapper;
    private final Validator validator;
    private final AtomicInteger calls = new AtomicInteger();
    private final AtomicInteger authCalls = new AtomicInteger();

    public Lab(ObjectMapper mapper, Validator validator) { this.mapper = mapper; this.validator = validator; }
    public static void main(String[] args) { SpringApplication.run(Lab.class, args); }

    public enum Sex { MALE, FEMALE }
    public static class Condition {
        @NotNull public Sex sex;
    }
    public static class Query {
        @NotNull @Size(min=1) public String agentNo;
        @NotNull @Min(1) @Max(100) public Integer page;
        @NotNull @Size(min=1) @Valid public List<@NotNull Condition> conditions;
    }

    // Synthetic local authentication fixture, not an OAuth implementation.
    @PostMapping("/token")
    public Map<String, Object> token(@RequestBody Map<String, String> body) {
        if (!"local-client".equals(body.get("client_id"))) throw new ResponseStatusException(HttpStatus.UNAUTHORIZED);
        authCalls.incrementAndGet();
        return Map.of("data", Map.of("access_token", "java-lab-token"));
    }
    @GetMapping("/metrics")
    public Map<String, Integer> metrics() { return Map.of("calls", calls.get(), "authCalls", authCalls.get()); }
    private void authorize(String authorization) {
        if (!"Bearer java-lab-token".equals(authorization)) throw new ResponseStatusException(HttpStatus.UNAUTHORIZED);
    }
    private Map<String, Object> echo(Query body) { return Map.of("code", 0, "received", body); }

    @Operation(summary="Search customers using a validated DTO")
    @PostMapping("/typed/query")
    public Map<String, Object> typed(@RequestHeader("Authorization") String authorization, @Valid @RequestBody Query body) {
        authorize(authorization);
        calls.incrementAndGet();
        return echo(body);
    }

    private Map<String, Object> mapQuery(String authorization, Map<String, Object> body) {
        authorize(authorization);
        calls.incrementAndGet();
        Query query;
        try { query = mapper.convertValue(body, Query.class); }
        catch (IllegalArgumentException ex) { return Map.of("code", 1002, "message", "Invalid query types"); }
        if (!validator.validate(query).isEmpty()) return Map.of("code", 1002, "message", "Invalid query constraints");
        return echo(query);
    }
    @Operation(summary="Legacy Map input: business constraints are absent from its OpenAPI")
    @PostMapping("/map/query")
    public Map<String, Object> rawMap(@RequestHeader("Authorization") String authorization, @RequestBody Map<String, Object> body) {
        return mapQuery(authorization, body);
    }
    @Operation(summary="Same Map handler, with an explicit source request contract")
    @PostMapping("/documented-map/query")
    public Map<String, Object> documentedMap(@RequestHeader("Authorization") String authorization,
        @io.swagger.v3.oas.annotations.parameters.RequestBody(required=true,
            content=@Content(mediaType="application/json", schema=@Schema(implementation=Query.class)))
        @RequestBody Map<String, Object> body) {
        return mapQuery(authorization, body);
    }
}
