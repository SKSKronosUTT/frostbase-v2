import { expect, test } from "@playwright/test";

const ADMIN = process.env.E2E_ADMIN_USER || "admin";
const PASSWORD = process.env.E2E_ADMIN_PASSWORD || process.env.ADMIN_PASSWORD;

async function csrfToken(context) {
  const cookies = await context.cookies();
  return cookies.find((item) => item.name === "frostbase_csrf")?.value || "";
}

test("teléfono formateado y cambio obligatorio de contraseña del conductor", async ({
  page,
}) => {
  const api = page.context().request;
  const suffix = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
  const email = `e2e.driver.${suffix}@frostbase.local`;
  const firstName = "E2E";
  const lastName = `Conductor ${suffix}`;

  try {
    await page.goto("/drivers.html");
    await page.getByRole("button", { name: "Nuevo conductor" }).click();
    await expect(page.locator("#driverModal")).toBeVisible();

    // El teléfono inválido se detecta en el cliente, sin llamar a la API.
    await page.locator("#driverFirstName").fill(firstName);
    await page.locator("#driverLastName").fill(lastName);
    await page.locator("#driverEmail").fill(email);
    await page.locator("#driverPhone").fill("123");
    await page.locator("#driverBirthdate").fill("1990-05-15");
    await page.locator("#driverSubmit").click();
    await expect(page.locator("#driverPhone-error")).toHaveText(/10 y 15 dígitos/);
    await expect(page.locator("#driverModal")).toBeVisible();

    // Un teléfono con separadores se normaliza y se guarda.
    await page.locator("#driverPhone").fill("664-555-0199");
    await page.locator("#driverSubmit").click();
    await expect(page.locator("#secretModal")).toBeVisible({ timeout: 10_000 });
    const generatedPassword = (await page.locator("#secretValue").innerText()).trim();
    expect(generatedPassword.length).toBeGreaterThanOrEqual(12);
    await expect(page.getByText("Conductor registrado correctamente.")).toBeVisible();
    await page.locator("#secretModal .modal__footer [data-close]").click();

    await page.locator("#driverSearch").fill(email);
    await expect(page.locator("#driversTableBody")).toContainText("6645550199");
    await expect(page.locator("#driversTableBody")).not.toContainText("664-555-0199");

    // Al entrar con la contraseña temporal, el portal exige cambiarla.
    await page.context().clearCookies();
    await page.goto("/login.html");
    await page.locator("#identifier").fill(email);
    await page.locator("#password").fill(generatedPassword);
    await page.getByRole("button", { name: "Entrar al panel" }).click();
    await expect(page).toHaveURL(/driver\.html/, { timeout: 15_000 });

    await expect(page.locator("#passwordChangeOverlay")).toBeVisible({
      timeout: 10_000,
    });
    await expect(page.locator("#passwordChangeClose")).toHaveCount(0);
    await page.keyboard.press("Escape");
    await expect(page.locator("#passwordChangeOverlay")).toBeVisible();

    const newPassword = `Nueva-${suffix}-Clave1`;
    await page.locator("#currentPassword").fill(generatedPassword);
    await page.locator("#newPassword").fill(newPassword);
    await page.locator("#confirmPassword").fill(newPassword);
    await page.locator("#passwordChangeSubmit").click();

    await expect(page.locator("#passwordChangeOverlay")).toHaveCount(0, {
      timeout: 15_000,
    });
    await expect(page.locator("#driverName")).toContainText(firstName);
    await expect(page.locator("#tripBadge")).toBeVisible();
  } finally {
    // Limpieza: volver a entrar como admin y desactivar el conductor de prueba.
    const adminLogin = await api
      .post("/api/v1/auth/login", {
        data: { identifier: ADMIN, password: PASSWORD },
      })
      .catch(() => null);
    if (adminLogin?.ok()) {
      const csrf = await csrfToken(page.context());
      const list = await api
        .get(
          `/api/v1/drivers?search=${encodeURIComponent(email)}&page_size=5&active=true`
        )
        .catch(() => null);
      const items = list?.ok() ? (await list.json()).items || [] : [];
      for (const driver of items) {
        if (driver.email === email) {
          await api
            .delete(`/api/v1/drivers/${driver.id}`, {
              headers: { "X-CSRF-Token": csrf },
            })
            .catch(() => null);
        }
      }
    }
  }
});
