/** A fetch that keeps at most `limit` requests in flight; the rest wait
 * their turn, first come first served.
 *
 * Why (#941): the server needs two database connections for each request,
 * and its pool is small. A browser on plain HTTP sends at most six requests
 * at a time to one address, but behind an HTTP/2 proxy a page sends every
 * request at once, and the Overview reads about twenty things when it
 * loads. Past the pool's size, requests wait 30 seconds and fail. */
export function limitConcurrency(fetchFn: typeof fetch, limit: number): typeof fetch {
  let active = 0;
  const waiting: (() => void)[] = [];
  return async (...args: Parameters<typeof fetch>) => {
    if (active >= limit) {
      // The finishing request hands its slot straight to the next in line,
      // so `active` already counts this one when it resumes.
      await new Promise<void>((resolve) => waiting.push(resolve));
    } else {
      active += 1;
    }
    try {
      return await fetchFn(...args);
    } finally {
      const next = waiting.shift();
      if (next) next();
      else active -= 1;
    }
  };
}
