# Bank Account (OOP project) - code up to Part 5 of 5

# ===== UPDATED IN PART 5: lines ending with '# NEW' are today's additions =====
# Bank Account - Part 5: the Bank class and transfers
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

class SavingsAccount(BankAccount):
    def __init__(self, owner, balance=0, rate=0.03):
        super().__init__(owner, balance)
        self.rate = rate

    def add_interest(self):
        interest = round(self.balance * self.rate, 2)
        self.deposit(interest)
        return interest

class Bank:  # NEW
    def __init__(self, name):  # NEW
        self.name = name  # NEW
        self.accounts = {}  # NEW

    def open_account(self, account):  # NEW
        self.accounts[account.owner] = account  # NEW
        return account  # NEW

    def transfer(self, sender, receiver, amount):  # NEW
        source = self.accounts[sender]  # NEW
        target = self.accounts[receiver]  # NEW
        source.withdraw(amount)  # NEW
        target.deposit(amount)  # NEW

    def total_deposits(self):  # NEW
        total = 0  # NEW
        for account in self.accounts.values():  # NEW
            total += account.balance  # NEW
        return total  # NEW

bank = Bank("CodingForFreedom Bank")  # NEW
bank.open_account(BankAccount("Amina", 500))  # NEW
bank.open_account(SavingsAccount("Brian", 1000))  # NEW

bank.transfer("Brian", "Amina", 250)  # NEW
try:  # NEW
    bank.transfer("Amina", "Brian", 5000)  # NEW
except InsufficientFundsError as error:  # NEW
    print(f"Transfer declined: {error}")  # NEW

print(f"{bank.name} accounts:")  # NEW
for account in bank.accounts.values():  # NEW
    print(f"  {account}")  # NEW
print(f"Total deposits: {bank.total_deposits():.2f}")  # NEW
