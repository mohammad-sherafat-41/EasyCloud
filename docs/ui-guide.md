# EasyCloud Dashboard UI Guide

This guide walks through the **4-level Card-First App Workspace** and infrastructure overview pages of EasyCloud.

## 1. Infrastructure & Services Overview (`نمای کلی`)

Displays real-time host metrics (`RAM`, `Disk`), running systemd services (`docker`, `containerd`, `nginx`, `fail2ban`, `server-dashboard`, `github-actions-runner`), and Kubernetes readiness checks (`overlay`, `br_netfilter`, `ip_forward`, `containerd_systemd_cgroup`, `k3s_installed`).

![Infrastructure Overview](images/overview.png)

## 2. Create Project & Provider Authorization (`سطح ۲ · ساخت پروژه`)

Choose a source provider (`GitHub`, `GitLab`, `Archive .zip/.tar.gz`, or `Docker Image`). If provider authorization is missing, an inline authorization prompt appears right in the flow and returns to the repository picker after verification.

![Create Project Provider Auth](images/create-project-auth.png)

All form fields are explicitly labeled (`نام پروژه`, `مخزن سورس / نام ایمیج Docker`, `مسیر پوشه در مخزن (Subfolder)`) and include an interactive **Namespace / Environment** selector (`dev`, `test`, `prod`, or `سفارشی (Custom)`).

![Create Project with Custom Namespace](images/create-project-namespace.png)

## 3. Project Environments (`سطح ۳ · محیط‌های اجرایی`)

Each project automatically surfaces standard environments (`dev`, `test`, `prod`) alongside any custom namespace (highlighted with the `اصلی` badge) and live pod/resource metrics.

![Project Environments](images/project-environments.png)

## 4. Service Resource Cards (`سطح ۴ · مدیریت منابع سرویس`)

Clicking any environment opens dedicated interactive cards for **Disk (PVC)**, **CPU** (with S/M/L presets), **Memory (RAM)** (with S/M/L presets), **Domain / Network / Replicas** (with one-click random subdomain generation), and **Actions / APK / Logs**.

![Service Resource Management Cards](images/service-resources.png)
