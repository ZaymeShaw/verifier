package example;

import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import jakarta.enterprise.context.ApplicationScoped;
import jakarta.validation.Valid;
import jakarta.validation.constraints.*;
import jakarta.ws.rs.*;
import jakarta.ws.rs.core.MediaType;
import org.eclipse.microprofile.openapi.annotations.Operation;

@Path("/")
@ApplicationScoped
@Produces(MediaType.APPLICATION_JSON)
@Consumes(MediaType.APPLICATION_JSON)
public class QueryResource {
    private final AtomicInteger calls = new AtomicInteger();
    private final AtomicInteger authCalls = new AtomicInteger();
    public enum Sex { MALE, FEMALE }
    public static class Condition { @NotNull public Sex sex; }
    public static class Query {
        @NotNull @Size(min=1) public String agentNo;
        @NotNull @Min(1) @Max(100) public Integer page;
        @NotNull @Size(min=1) @Valid public List<@NotNull Condition> conditions;
    }
    @POST @Path("token")
    public Map<String, Object> token(Map<String, String> body) {
        if (!"local-client".equals(body.get("client_id"))) throw new NotAuthorizedException("Bearer");
        authCalls.incrementAndGet();
        return Map.of("data", Map.of("access_token", "java-lab-token"));
    }
    @GET @Path("metrics")
    public Map<String, Integer> metrics() { return Map.of("calls", calls.get(), "authCalls", authCalls.get()); }
    @POST @Path("typed/query")
    @Operation(summary="Search customers using JAX-RS and Bean Validation")
    public Map<String, Object> query(@HeaderParam("Authorization") String authorization, @Valid Query body) {
        if (!"Bearer java-lab-token".equals(authorization)) throw new NotAuthorizedException("Bearer");
        calls.incrementAndGet();
        return Map.of("code", 0, "received", body);
    }
}
