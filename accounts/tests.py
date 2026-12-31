from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class AccountTests(TestCase):
    def test_signup_creates_authenticated_user(self):
        response = self.client.post(reverse("signup"), {
            "username": "listener",
            "password1": "Long-enough-password-123",
            "password2": "Long-enough-password-123",
        })
        self.assertRedirects(response, reverse("home"))
        self.assertTrue(get_user_model().objects.filter(username="listener").exists())
        self.assertEqual(int(self.client.session["_auth_user_id"]), get_user_model().objects.get(username="listener").pk)

    def test_signup_rejects_weak_password(self):
        response = self.client.post(reverse("signup"), {"username": "weak", "password1": "1", "password2": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(get_user_model().objects.filter(username="weak").exists())

    def test_protected_page_uses_the_app_login_and_returns(self):
        get_user_model().objects.create_user("listener", password="password")
        response = self.client.get(reverse("dashboard"))
        self.assertRedirects(response, f"{reverse('login')}?next={reverse('dashboard')}")
        response = self.client.post(response.url, {"username": "listener", "password": "password"})
        self.assertRedirects(response, reverse("dashboard"), fetch_redirect_response=False)

    def test_login_and_logout(self):
        get_user_model().objects.create_user("listener", password="password")
        self.assertRedirects(self.client.post(reverse("login"), {"username": "listener", "password": "password"}), reverse("home"))
        self.assertRedirects(self.client.post(reverse("logout")), reverse("home"))
