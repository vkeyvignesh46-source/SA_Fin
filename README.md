# SA Finance Management

Starter full-stack project: React + Tailwind CSS + Django REST Framework + MySQL.

## Backend (PowerShell)
```powershell
cd backend
py -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
py manage.py makemigrations core
py manage.py migrate
py manage.py createsuperuser
py manage.py runserver
```
Backend: http://127.0.0.1:8000 | Django admin: http://127.0.0.1:8000/django-admin/

## MySQL
Create a database named `sa_finance`, then set DB_NAME, DB_USER, DB_PASSWORD, DB_HOST and DB_PORT in backend/.env. Leave DB_NAME blank to use SQLite for a quick local test.

## Frontend (new terminal)
```powershell
cd frontend
npm install
Copy-Item .env.example .env
npm run dev
```
Frontend: http://localhost:5173

Login with the superuser credentials created by `createsuperuser`.

## Included
Admin-only JWT login; customer CRUD and photo upload; loan CRUD; payment CRUD; public landing page content; admin account management; dashboard summary. Customer login is intentionally not included.

This is a development starter. Before real financial use, add audit logs, backups, HTTPS, strict role permissions, input/file validation, secure deployment settings, and have the loan/payment calculations and legal requirements reviewed.

## Loan and payment updates

- Loan repayment frequency can be **Monthly** or **Weekly**.
- Interest uses the flat/simple annual-rate formula: `Principal × annual interest rate (%) × term in months ÷ 1200`.
- Total payable = principal + calculated interest.
- Monthly instalment count = term in months. Weekly count = rounded-up `(term in months × 52 ÷ 12)`.
- Instalment amount = total payable ÷ instalment count. Amounts are estimates; the final instalment may need a small rounding adjustment.
- A payment with a `paid_date` is automatically marked **Paid**. An unpaid payment whose due date is before today is automatically marked **Overdue** when payment records or the dashboard are loaded.

## Apply backend database changes

From the `backend` folder, activate your virtual environment and run:

```bash
pip install -r requirements.txt
py manage.py migrate
py manage.py runserver
```

Run the frontend in a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Customer photos are stored under `backend/media/customers/`. Keep the `media` folder and configure regular backups for customer records and uploaded images.
