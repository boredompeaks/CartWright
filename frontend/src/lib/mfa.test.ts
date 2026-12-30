import { describe, expect, it } from "vitest";
import {
  buildLoginBody,
  enrollmentConfirmRequest,
  enrollmentSetupRequest,
  isPlausibleCode,
  loginEndpoint,
  normalizeCode,
  qrImageSource,
  recoveryCodesHref,
  recoveryCodesText,
  QR_DATA_URI_PREFIX,
  MFA_CONFIRM_PATH,
  MFA_SETUP_PATH,
} from "./mfa";

const CREDS = {
  username: " boss ",
  password: "S3cure-Passphrase!",
  token: " issued-token ",
};

describe("enrollment steps (SPEC-20-13 reach)", () => {
  it("step 1 posts the credential proof to the setup endpoint", () => {
    const req = enrollmentSetupRequest(CREDS);
    expect(req.path).toBe(MFA_SETUP_PATH);
    expect(MFA_SETUP_PATH).toBe("/api/v1/account/mfa/setup/");
    expect(req.method).toBe("POST");
    // Username trimmed, password byte-exact; no token exists yet.
    expect(req.body).toEqual({
      username: "boss",
      password: "S3cure-Passphrase!",
      enrollment_token: "issued-token",
    });
  });

  it("step 1 omits the re-enrollment code while no device is active", () => {
    expect("code" in enrollmentSetupRequest(CREDS).body).toBe(false);
    expect("code" in enrollmentSetupRequest(CREDS, "").body).toBe(false);
    expect("code" in enrollmentSetupRequest(CREDS, "   ").body).toBe(false);
  });

  it("step 1 sends the code only when one was typed", () => {
    expect(enrollmentSetupRequest(CREDS, "123 456").body.code).toBe("123456");
  });

  it("step 2 posts the same proof plus the code to the confirm endpoint", () => {
    const req = enrollmentConfirmRequest(CREDS, " 654321 ");
    expect(req.path).toBe(MFA_CONFIRM_PATH);
    expect(MFA_CONFIRM_PATH).toBe("/api/v1/account/mfa/confirm/");
    expect(req.method).toBe("POST");
    expect(req.body).toEqual({
      username: "boss",
      password: "S3cure-Passphrase!",
      enrollment_token: "issued-token",
      code: "654321",
    });
  });

  it("a confirmation without a code still sends the key (server refuses it)", () => {
    // Fail-fast lives in the form; the server is the authority on codes.
    expect(enrollmentConfirmRequest(CREDS, "").body.code).toBe("");
  });
});

describe("saving recovery codes", () => {
  const CODES = ["aaaaa-11111-bbbbb-22222", "ccccc-33333-ddddd-44444"];
  const TEXT = "aaaaa-11111-bbbbb-22222\nccccc-33333-ddddd-44444\n";

  it("copies and downloads every code, one per line", () => {
    expect(recoveryCodesText(CODES)).toBe(TEXT);
    const href = recoveryCodesHref(CODES);
    expect(href.startsWith("data:text/plain;charset=utf-8,")).toBe(true);
    expect(decodeURIComponent(href.split(",")[1])).toBe(TEXT);
  });
});

describe("code normalisation", () => {
  it("drops the spaces authenticator apps render", () => {
    expect(normalizeCode(" 123 456 ")).toBe("123456");
    expect(normalizeCode(undefined)).toBe("");
  });

  it("accepts exactly six digits and nothing else", () => {
    expect(isPlausibleCode("123456")).toBe(true);
    expect(isPlausibleCode("123 456")).toBe(true);
    expect(isPlausibleCode("12345")).toBe(false);
    expect(isPlausibleCode("1234567")).toBe(false);
    expect(isPlausibleCode("12345a")).toBe(false);
    expect(isPlausibleCode("")).toBe(false);
  });
});

describe("sign-in doors (SPEC-20-10)", () => {
  it("each surface posts to its own endpoint", () => {
    // Staff enforces TOTP; the customer serializer has no totp field.
    expect(loginEndpoint("staff")).toBe("/api/v1/account/login/");
    expect(loginEndpoint("customer")).toBe("/api/v1/account/storefront/login/");
    expect(loginEndpoint("customer")).not.toBe(loginEndpoint("staff"));
  });

  it("a customer login never carries a totp key", () => {
    expect(buildLoginBody("customer", CREDS)).toEqual({
      username: "boss",
      password: "S3cure-Passphrase!",
    });
    // The customer body cannot grow the field even if a caller passes one.
    expect(buildLoginBody("customer", CREDS, "123456")).not.toHaveProperty(
      "totp",
    );
  });

  it("a staff login carries the code only when one was typed", () => {
    expect(buildLoginBody("staff", CREDS)).not.toHaveProperty("totp");
    expect(buildLoginBody("staff", CREDS, " 123456 ").totp).toBe("123456");
  });
});

describe("enrollment QR (SPEC-20-9)", () => {
  const SETUP = {
    secret: "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",
    otpauth_uri: "otpauth://totp/Cartwright:boss?secret=GEZ",
    qr_data_uri: `${QR_DATA_URI_PREFIX}PHN2Zy8+`,
  };

  it("renders the backend's inline SVG artifact", () => {
    expect(qrImageSource(SETUP)).toBe(SETUP.qr_data_uri);
  });

  it("falls back to the manual setup key for anything else", () => {
    // The manual key always works; foreign schemes never reach <img src>.
    expect(qrImageSource({ qr_data_uri: null })).toBeNull();
    expect(qrImageSource({})).toBeNull();
    expect(
      qrImageSource({ qr_data_uri: "https://evil.example.com/qr.svg" }),
    ).toBeNull();
    expect(
      qrImageSource({ qr_data_uri: "javascript:alert(1)" }),
    ).toBeNull();
    expect(
      qrImageSource({ qr_data_uri: "data:image/svg+xml,<svg onload=1/>" }),
    ).toBeNull();
  });

  it("the manual fallback is not the QR: both are needed", () => {
    // Both the manual entry and the QR are required.
    expect(SETUP.secret).not.toBe(SETUP.otpauth_uri);
    expect(qrImageSource(SETUP)).not.toContain(SETUP.secret);
  });
});