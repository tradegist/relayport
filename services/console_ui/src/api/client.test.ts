import { describe, expect, it, vi } from "vitest";

import { ApiError, apiRequest, CSRF_HEADER, errorMessageWithWait } from "./client";

function stubFetch(response: Response | Error) {
  const fetchMock = vi.fn<typeof fetch>(() =>
    response instanceof Error ? Promise.reject(response) : Promise.resolve(response),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function sentHeaders(fetchMock: ReturnType<typeof stubFetch>): Record<string, string> {
  return fetchMock.mock.calls[0]?.[1]?.headers as Record<string, string>;
}

async function rejection(promise: Promise<unknown>): Promise<ApiError> {
  try {
    await promise;
  } catch (error) {
    if (error instanceof ApiError) return error;
    throw error;
  }
  throw new Error("Expected the request to be rejected");
}

describe("apiRequest", () => {
  it("sends the CSRF header on a state-changing request", async () => {
    const fetchMock = stubFetch(Response.json({ ok: true }));

    await apiRequest("POST", "/notifiers", { name: "x" });

    expect(fetchMock).toHaveBeenCalledWith(
      "/console/api/notifiers",
      expect.objectContaining({ method: "POST", credentials: "same-origin" }),
    );
    expect(sentHeaders(fetchMock)[CSRF_HEADER]).toBe("1");
    expect(sentHeaders(fetchMock)["Content-Type"]).toBe("application/json");
  });

  it("does not send the CSRF header on a GET", async () => {
    const fetchMock = stubFetch(Response.json({}));

    await apiRequest("GET", "/notifiers");

    expect(sentHeaders(fetchMock)).not.toHaveProperty(CSRF_HEADER);
  });

  it("returns undefined for 204", async () => {
    stubFetch(new Response(null, { status: 204 }));

    await expect(apiRequest("DELETE", "/session")).resolves.toBeUndefined();
  });

  it("turns the API's error body into an ApiError with its fields", async () => {
    stubFetch(
      Response.json(
        {
          error: "Invalid request",
          fields: { "settings.url": "URL has no host" },
        },
        { status: 400 },
      ),
    );

    const error = await rejection(apiRequest("POST", "/notifiers", {}));

    expect(error.status).toBe(400);
    expect(error.message).toBe("Invalid request");
    expect(error.fields).toEqual({ "settings.url": "URL has no host" });
  });

  it("reads Retry-After", async () => {
    stubFetch(
      Response.json(
        { error: "Too many login attempts" },
        { status: 429, headers: { "Retry-After": "840" } },
      ),
    );

    const error = await rejection(apiRequest("POST", "/session", {}));

    expect(error.retryAfterS).toBe(840);
  });

  it("explains a proxy error that has no JSON body", async () => {
    stubFetch(new Response("", { status: 502 }));

    const error = await rejection(apiRequest("GET", "/notifiers"));

    expect(error.status).toBe(502);
    expect(error.message).toContain("not responding (HTTP 502)");
  });

  it("reports a network failure as status 0", async () => {
    stubFetch(new TypeError("Failed to fetch"));

    const error = await rejection(apiRequest("GET", "/notifiers"));

    expect(error.status).toBe(0);
    expect(error.message).toContain("Could not reach RelayPort");
  });
});

describe("errorMessageWithWait", () => {
  it("adds when to try again to a message without a final full stop", () => {
    const error = new ApiError(429, "Too many Google sign-ins — try again later", {
      retryAfterS: 40,
    });

    expect(errorMessageWithWait(error)).toBe(
      "Too many Google sign-ins — try again later. You can try again in 40 seconds.",
    );
  });

  it("adds no second full stop to a message that ends with one", async () => {
    stubFetch(new Response("", { status: 429, headers: { "Retry-After": "600" } }));

    const error = await rejection(apiRequest("POST", "/google-accounts/sign-ins", {}));

    expect(errorMessageWithWait(error)).toBe(
      "The request failed (HTTP 429). You can try again in 10 minutes.",
    );
  });

  it("leaves a message as it is when the server gave no wait", () => {
    expect(errorMessageWithWait(new ApiError(400, "Invalid request"))).toBe("Invalid request");
  });
});
