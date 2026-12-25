# Bank Account (OOP project) - code up to Part 4 of 5

# ===== UPDATED IN PART 4: lines ending with '# NEW' are today's additions =====
# Bank Account - Part 4: inheritance with SavingsAccount
class InsufficientFundsError(Exception):
    """Raised when a withdrawal is bigger than the balance."""

class BankAccount:
    def __init__(self, owner, balance=0):
        self.owner = owner
        self.balance = balance
        self.history = []

    def _record(self, kind, amount):
        self.history.append((kind, amount, self.balance))

    def deposit(self, amount):
        if amount <= 0:
            raise ValueError("Deposit must be positive")
        self.balance += amount
        self._record("deposit", amount)
        return self.balance

    def withdraw(self, amount):
        if amount > self.balance:
            raise InsufficientFundsError(f"Balance {self.balance} is less than {amount}")
        self.balance -= amount
        self._record("withdraw", amount)
        return self.balance

    def statement(self):
        print(f"Statement for {self.owner}")
        for kind, amount, balance in self.history:
            print(f"  {kind:<9}{amount:>8.2f}{balance:>10.2f}")

    def __str__(self):
        return f"{self.owner}: {self.balance:.2f}"

class SavingsAccount(BankAccount):  # NEW
    def __init__(self, owner, balance=0, rate=0.03):  # NEW
        super().__init__(owner, balance)  # NEW
        self.rate = rate  # NEW

    def add_interest(self):  # NEW
        interest = round(self.balance * self.rate, 2)  # NEW
        self.deposit(interest)  # NEW
        return interest  # NEW

savings = SavingsAccount("Brian", 1000, rate=0.04)  # NEW
print(f"Interest added: {savings.add_interest()}")  # NEW
print(savings)  # NEW
savings.statement()  # NEW
