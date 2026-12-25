# Bank Account (OOP project) - code up to Part 3 of 5

# ===== UPDATED IN PART 3: lines ending with '# NEW' are today's additions =====
# Bank Account - Part 3: transaction history and __str__
class InsufficientFundsError(Exception):
    """Raised when a withdrawal is bigger than the balance."""

class BankAccount:
    def __init__(self, owner, balance=0):
        self.owner = owner
        self.balance = balance
        self.history = []  # NEW

    def _record(self, kind, amount):  # NEW
        self.history.append((kind, amount, self.balance))  # NEW

    def deposit(self, amount):
        if amount <= 0:
            raise ValueError("Deposit must be positive")
        self.balance += amount
        self._record("deposit", amount)  # NEW
        return self.balance

    def withdraw(self, amount):
        if amount > self.balance:
            raise InsufficientFundsError(f"Balance {self.balance} is less than {amount}")
        self.balance -= amount
        self._record("withdraw", amount)  # NEW
        return self.balance

    def statement(self):  # NEW
        print(f"Statement for {self.owner}")  # NEW
        for kind, amount, balance in self.history:  # NEW
            print(f"  {kind:<9}{amount:>8.2f}{balance:>10.2f}")  # NEW

    def __str__(self):  # NEW
        return f"{self.owner}: {self.balance:.2f}"  # NEW

account = BankAccount("Amina", 100)
account.deposit(50)
account.withdraw(30)  # NEW
account.deposit(200)  # NEW

print(account)  # NEW
account.statement()  # NEW
