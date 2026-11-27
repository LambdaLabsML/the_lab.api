import { SharedSnapshot } from "../lib/shared-snapshot";
import { getQueue } from "./api";

// The overview monitor already reads this data. Reuse that successful snapshot
// for the Queue's first paint, and still revalidate whenever either view asks.
export const queueSnapshots = new SharedSnapshot(getQueue);
