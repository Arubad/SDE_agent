import { describe, expect, it } from "vitest";
import { ipBucket } from "../src/limits";

describe("ipBucket", () => {
  it("keeps IPv4 addresses as they are", () => {
    expect(ipBucket("198.51.100.7")).toBe("198.51.100.7");
    expect(ipBucket(" 198.51.100.7 ")).toBe("198.51.100.7");
  });

  it("keys IPv6 by its /64, whatever the spelling", () => {
    const want = "2001:db8:1:2::/64";
    for (const ip of ["2001:db8:1:2::1", "2001:0db8:0001:0002:ffff:ffff:ffff:ffff", "2001:DB8:1:2:0:0:0:9",
      "[2001:db8:1:2::5]", "2001:db8:1:2::1%eth0", "2001:db8:1:2:a:b:1.2.3.4"]) {
      expect(ipBucket(ip), ip).toBe(want);
    }
    expect(ipBucket("2001:db8:1:3::1")).toBe("2001:db8:1:3::/64");
    expect(ipBucket("2001:db8::1")).toBe("2001:db8:0:0::/64");
    expect(ipBucket("::1")).toBe("0:0:0:0::/64");
  });

  it("treats IPv4-mapped IPv6 as the IPv4 address", () => {
    expect(ipBucket("::ffff:198.51.100.7")).toBe("198.51.100.7");
    expect(ipBucket("::ffff:c633:6407")).toBe("198.51.100.7");
    expect(ipBucket("0:0:0:0:0:ffff:198.51.100.7")).toBe("198.51.100.7");
  });

  it("leaves unparseable input as given", () => {
    for (const ip of ["1::2::3", "1:2:3:4:5:6:7:8:9", "12345::", "::ffff:1.2.3.999", "unknown"]) {
      expect(ipBucket(ip)).toBe(ip.toLowerCase());
    }
  });
});
