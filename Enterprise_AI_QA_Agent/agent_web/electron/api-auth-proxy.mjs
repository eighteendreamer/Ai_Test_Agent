export function bearerAuthorizationValue(apiToken) {
  const token = typeof apiToken === "string" ? apiToken.trim() : "";
  return token ? `Bearer ${token}` : "";
}

function hasPersonalAuthorization(value) {
  if (Array.isArray(value)) return value.some(hasPersonalAuthorization);
  // Routing only: even an invalid personal credential must reach backend
  // verification instead of silently receiving the proxy's shared identity.
  return typeof value === "string" && /^\s*Bearer\s+qaop_/i.test(value);
}

export function applyApiAuthorization(headers, apiToken) {
  const result = {};
  if (Array.isArray(headers)) {
    for (const [name, value] of headers) {
      result[String(name)] = String(value);
    }
  } else if (headers && typeof headers.forEach === "function") {
    headers.forEach((value, name) => {
      result[String(name)] = String(value);
    });
  } else if (headers && typeof headers === "object") {
    Object.assign(result, headers);
  }

  const authorization = bearerAuthorizationValue(apiToken);
  if (!authorization || Object.entries(result).some(([name, value]) =>
    name.toLowerCase() === "authorization" && hasPersonalAuthorization(value))) {
    return result;
  }

  for (const name of Object.keys(result)) {
    if (name.toLowerCase() === "authorization") {
      delete result[name];
    }
  }
  result.authorization = authorization;
  return result;
}

export function attachApiAuthorization(proxy, apiToken) {
  const authorization = bearerAuthorizationValue(apiToken);
  if (!authorization) {
    return;
  }

  proxy.on("proxyReq", (proxyRequest) => {
    if (hasPersonalAuthorization(proxyRequest.getHeader?.("authorization"))) return;
    proxyRequest.setHeader("authorization", authorization);
  });
}

export function createApiProxyOptions(target, apiToken) {
  return {
    target,
    changeOrigin: true,
    configure(proxy) {
      attachApiAuthorization(proxy, apiToken);
    },
  };
}
