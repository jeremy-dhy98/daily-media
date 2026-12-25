# Bank Account (OOP project) - code up to Part 2 of 5

# ===== UPDATED IN PART 2: lines ending with '# NEW' are today's additions =====
# Bank Account - Part 2: withdrawals, validation and custom errors
class InsufficientFundsError(Exception):  # NEW
    """Raised when a withdrawal is bigger than the balance."""  # NEW

class BankAccount:
    def __init__(self, owner, balance=0):
        self.owner = owner
        self.balance = balance

    def deposit(self, amount):
        if amount <= 0:  # NEW
            raise ValueError("Deposit must be positive")  # NEW
        self.balance += amount
        return self.balance  # NEW

    def withdraw(self, amount):  # NEW
        if amount > self.balance:  # NEW
            raise InsufficientFundsError(f"Balance {self.balance} is less than {amount}")  # NEW
        self.balance -= amount  # NEW
        return self.balance

account = BankAccount("Amina", 100)
account.deposit(50)

try:  # NEW
    account.withdraw(500)  # NEW
except InsufficientFundsError as error:  # NEW
    print(f"Declined: {error}")  # NEW

try:  # NEW
    account.deposit(-20)  # NEW
except ValueError as error:  # NEW
    print(f"Error: {error}")  # NEW

print(f"{account.owner} has {account.balance}")
